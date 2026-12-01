from datetime import timedelta

import httpx
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from ..checking import check_connection, check_task
from ..configuration import queue_connection_tests, save_task_configuration
from ..models import Delivery, Detection, MonitorTask, ObservedObject, RequestCache, UpdateEvent, WebhookChannel
from ..registry_http import RegistryHTTP
from ..source_errors import SourceError
from ..sources import SourceClient


class RegistryFlowTests(TestCase):
    def task(self, source, target, rules, *, enabled=True, **options):
        task = MonitorTask(name=target, source=source, registry_target=target, enabled=enabled,
                           notify_on_first_check=False, **options)
        save_task_configuration(task, {Detection.Kind.VERSION: rules})
        task.channels.add(WebhookChannel.objects.create(name=target))
        return task

    def test_digest_and_dist_tag_changes_include_return_to_a_and_ignore_missing(self):
        docker = self.task("docker", "library/nginx", {"mode": "digest", "tag": "latest"})
        npm = self.task("npm", "@scope/package", {"mode": "dist_tag", "tag": "next"})
        phase = "a"

        def fixture(request):
            if request.url.host == "registry-1.docker.io":
                self.assertEqual(request.method, "HEAD")
                self.assertIn("application/vnd.oci.image.index.v1+json", request.headers["accept"])
                if phase == "missing":
                    return httpx.Response(404)
                return httpx.Response(200, headers={
                    "Docker-Content-Digest": "sha256:" + phase * 64,
                    "Content-Type": "application/vnd.oci.image.index.v1+json",
                })
            self.assertEqual(request.url.raw_path, b"/@scope%2Fpackage")
            return httpx.Response(200, json={
                "name": "@scope/package",
                "versions": {"1.0.0": {}, "2.0.0": {}},
                "dist-tags": {"next": {"a": "1.0.0", "b": "2.0.0", "missing": "3.0.0"}[phase]},
            })

        with httpx.Client(transport=httpx.MockTransport(fixture)) as http:
            for phase in ("a", "missing", "a", "b", "a", "a"):
                for task in (docker, npm):
                    check_task(task.pk, SourceClient(http))
                if phase == "missing":
                    self.assertEqual(docker.detections.get().last_value["current"], "sha256:" + "a" * 64)
                    self.assertEqual(npm.detections.get().last_value["current"], "1.0.0")
                    self.assertFalse(MonitorTask.objects.filter(pk__in=[docker.pk, npm.pk]).exclude(status="failed").exists())
        events = list(UpdateEvent.objects.order_by("discovered_at"))
        self.assertEqual([(row.event_type, row.old_value, row.new_value) for row in events], [
            ("image_digest_changed", "sha256:" + "a" * 64, "sha256:" + "b" * 64),
            ("dist_tag_changed", "1.0.0", "2.0.0"),
            ("image_digest_changed", "sha256:" + "b" * 64, "sha256:" + "a" * 64),
            ("dist_tag_changed", "2.0.0", "1.0.0"),
        ])
        self.assertEqual([row.details["tag"] for row in events], ["latest", "next", "latest", "next"])
        self.assertEqual(Delivery.objects.count(), 4)
        self.assertEqual(ObservedObject.objects.count(), 4)

    def test_maven_preview_empty_baseline_and_lower_release_after_restart(self):
        task = self.task("maven", "MixedArtifact", {}, enabled=False, maven_group="Org.Example")
        versions = []
        marker = "1"
        requests = []

        def respond(request):
            self.assertEqual(request.url.raw_path, b"/maven2/Org/Example/MixedArtifact/maven-metadata.xml")
            requests.append(request.headers.get("If-None-Match"))
            if requests[-1] == marker:
                return httpx.Response(304)
            listing = "".join(f"<version>{version}</version>" for version in versions)
            return httpx.Response(200, headers={"ETag": marker}, text=(
                "<metadata xmlns='urn:maven:metadata'><groupId>Org.Example</groupId>"
                "<artifactId>MixedArtifact</artifactId><versioning>"
                f"<versions>{listing}</versions><lastUpdated>{marker}</lastUpdated>"
                "</versioning></metadata>"
            ))

        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            queue_connection_tests([task.pk])
            check_connection(task.pk, SourceClient(http))
            task.refresh_from_db()
            self.assertEqual(task.connection_status, "ok")
            self.assertEqual(task.connection_preview["target"], "Org.Example:MixedArtifact")
            self.assertTrue(task.connection_preview["complete"])
            self.assertIsNone(task.detections.get().initialized_at)
            self.assertFalse(RequestCache.objects.exists())

            MonitorTask.objects.filter(pk=task.pk).update(enabled=True)
            check_task(task.pk, SourceClient(http))
            self.assertIsNotNone(task.detections.get().initialized_at)
            marker = "2"
            versions = ["2.0.Final", "2.1-SNAPSHOT"]
            check_task(task.pk, SourceClient(http))
            marker = "3"
            versions += ["1.9.Final"]
            check_task(task.pk, SourceClient(http))
            marker = "4"
            check_task(task.pk, SourceClient(http))
            check_task(task.pk, SourceClient(http))
            self.assertEqual(requests[-1], "4")

        self.assertEqual(set(UpdateEvent.objects.values_list("new_value", flat=True)), {"1.9.Final", "2.0.Final"})
        self.assertFalse(UpdateEvent.objects.filter(upstream_at__isnull=False).exists())
        self.assertEqual(Delivery.objects.count(), 2)

    @override_settings(REGISTRY_MAX_BYTES=64)
    def test_bounded_gzip_304_retry_and_schedule_for_rate_limit(self):
        from gzip import compress

        class Body(httpx.SyncByteStream):
            def __iter__(self):
                yield compress(b"x" * 65)

        statuses = iter((304, 304, 429, 200))
        values = []

        def respond(request):
            values.append(request.headers.get("If-None-Match"))
            status = next(statuses)
            if status == 429:
                return httpx.Response(429, headers={"Retry-After": "600"})
            if status == 200:
                return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=Body())
            return httpx.Response(status)

        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            client = RegistryHTTP(http, "npm")
            url = "https://example.test/registry/my-package"
            with self.assertRaises(SourceError) as cache_error:
                client.read(url, parse=lambda response: response.json())
            self.assertEqual(cache_error.exception.category, "cache")
            self.assertEqual(values, [None, None])
            before = timezone.now()
            with self.assertRaises(SourceError) as limit_error:
                client.read(url, parse=lambda response: response.json())
            self.assertEqual(limit_error.exception.category, "rate_limit")
            self.assertGreaterEqual(limit_error.exception.retry_at, before + timedelta(seconds=600))
            with self.assertRaises(SourceError) as size_error:
                client.read(url, parse=lambda response: response.json())
            self.assertEqual(size_error.exception.category, "limit")
        self.assertFalse(RequestCache.objects.exists())


class RegistryMigrationTests(TransactionTestCase):
    def test_upgrade_preserves_active_detection_queue_cache_events_and_deliveries(self):
        before = ("monitoring", "0009_proxy_configuration")
        after = ("monitoring", "0010_registry_sources")
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate([before])
        old = executor.loader.project_state([before]).apps
        now = timezone.now()
        models = {name: old.get_model("monitoring", name) for name in (
            "MonitorTask", "Detection", "ObservedObject", "RequestCache", "WebhookChannel", "UpdateEvent", "Delivery",
        )}
        task = models["MonitorTask"].objects.create(
            name="Existing task", owner="sample", repo="history", check_requested_at=now,
            connection_requested_at=now, connection_preview={"selected_count": 1}, schedule_revision=7,
        )
        item = models["Detection"].objects.create(
            task_id=task.pk, kind="release", initialized_at=now, generation=5, rules={"include_prereleases": False},
        )
        models["ObservedObject"].objects.create(
            detection_id=item.pk, generation=5, key="11", value="5.0", first_seen_at=now, last_seen_at=now,
        )
        models["RequestCache"].objects.create(key="prior-etag", etag='"etag"', payload={"entry": 1})
        saved = models["UpdateEvent"].objects.create(
            detection_id=item.pk, kind="release", event_type="release_published", new_value="5.0", discovered_at=now,
        )
        channel_ids = []
        for status in ("sent", "pending", "retry"):
            channel = models["WebhookChannel"].objects.create(name=f"Receiver {status}", alias=f"receiver-{status}")
            task.channels.add(channel)
            channel_ids.append(channel.pk)
            models["Delivery"].objects.create(event_id=saved.pk, channel_id=channel.pk, status=status, payload={"old": "data"})
        rows = {name: list(model.objects.order_by("pk").values()) for name, model in models.items()}

        upgraded = MigrationExecutor(connection)
        upgraded.migrate([after])
        apps = upgraded.loader.project_state([after]).apps
        for name, expected in rows.items():
            records = apps.get_model("monitoring", name).objects.order_by("pk")
            self.assertEqual(list(records.values(*expected[0])), expected)
        current = apps.get_model("monitoring", "MonitorTask").objects.get(pk=task.pk)
        self.assertCountEqual(current.channels.values_list("pk", flat=True), channel_ids)
        self.assertEqual((current.registry_target, current.registry_token_encrypted, current.registry_auth), ("", "", "anonymous"))
