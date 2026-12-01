import uuid
from datetime import timedelta

import httpx
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from sentinel.monitoring.checking import check_task
from sentinel.monitoring.configuration import save_task_configuration
from sentinel.monitoring.models import Delivery, Detection, MonitorTask, ObservedObject, RequestCache, UpdateEvent
from sentinel.monitoring.sources import SourceClient

from .test_migration_sources import old_digest


@override_settings(GITHUB_MIN_REQUEST_INTERVAL=0)
class PhaseTwoMigrationTests(TransactionTestCase):
    before = ("monitoring", "0002_monitoring_sources")
    after = ("monitoring", "0013_release_summaries")

    def test_upgrade_retains_legacy_sources_connection_results_and_cache(self):
        self.addCleanup(lambda: MigrationExecutor(connection).migrate([self.after]))
        executor = MigrationExecutor(connection)
        executor.migrate([self.before])
        prior = executor.loader.project_state([self.before]).apps
        now = timezone.now()
        rule = {"include": "v*", "exclude": "*-rc*"}
        sha, raw = "a" * 40, "b" * 40
        channel = prior.get_model("monitoring", "WebhookChannel").objects.create(
            name="Prior channel", url_env="PRIOR_WEBHOOK",
        )
        fixtures = {
            "github": {"owner": "group", "repo": "project"},
            "gitlab": {"gitlab_api_url": "https://gitlab.example/prefix/api/v4", "gitlab_project": "group/sub/project"},
            "git": {"git_remote_url": "git@git.example:group/project", "git_auth": "ssh_agent"},
        }
        prior_rows = {}
        for (source, fields), status in zip(fixtures.items(), ("sent", "pending", "retry"), strict=True):
            task = prior.get_model("monitoring", "MonitorTask").objects.create(
                **fields, source=source, name=source, enabled=source != "git", interval_minutes=37,
                check_requested_at=now, connection_requested_at=now, connection_checked_at=now,
                connection_status="failed" if source == "git" else "ok", request_revision=2,
                connection_request_revision=4, schedule_revision=4, connection_error="old error" if source == "git" else "",
            )
            task.channels.add(channel)
            item = prior.get_model("monitoring", "Detection").objects.create(
                task_id=task.pk, kind="tag", generation=3, revision=8, rules=rule,
                initialized_at=now, last_value={"count": 1, "sample": ["v1"]},
            )
            details = {"tag": "v1"}
            if source != "github":
                details["raw_oid"] = raw
            observed = prior.get_model("monitoring", "ObservedObject").objects.create(
                detection_id=item.pk, generation=3, key="v1", value=sha, details=details,
                first_seen_at=now, last_seen_at=now,
            )
            event = prior.get_model("monitoring", "UpdateEvent").objects.create(
                id=uuid.uuid4(), detection_id=item.pk, source=source, task_name=source, repository=source,
                kind="tag", event_type="tag_created", new_value=sha, discovered_at=now,
            )
            delivery = prior.get_model("monitoring", "Delivery").objects.create(
                event_id=event.pk, channel_id=channel.pk, status=status,
                payload={"event_id": str(event.pk), "source": source}, next_attempt_at=now + timedelta(minutes=5),
            )
            prior_rows[source] = (task, item.pk, observed.pk, event.pk, delivery.pk)

        identity = old_digest(["", "", ""])
        cache_keys = {
            "github": old_digest([
                "https://api.github.com/repos/group/project/tags?per_page=100",
                "application/vnd.github+json", "2026-03-10", identity,
            ]),
            "gitlab": old_digest([
                "gitlab-v4", "https://gitlab.example/prefix/api/v4/projects/group%2Fsub%2Fproject/repository/tags?per_page=100",
                "application/json", identity,
            ]),
        }
        for source, key in cache_keys.items():
            payload = {"name": "v1", "sha": sha}
            if source == "gitlab":
                payload.update(raw_oid=raw, upstream_at=None, url="")
            prior.get_model("monitoring", "RequestCache").objects.create(
                key=key, etag=f'"{source}-prior"', payload=[payload],
            )

        MigrationExecutor(connection).migrate([self.after])
        for source, (old, item_id, observed_id, event_id, delivery_id) in prior_rows.items():
            task = MonitorTask.objects.get(pk=old.pk)
            self.assertEqual(task.source, source)
            for name in (*fixtures[source], "enabled", "interval_minutes", "check_requested_at",
                         "connection_requested_at", "connection_checked_at", "connection_status",
                         "request_revision", "connection_request_revision", "schedule_revision", "connection_error"):
                self.assertEqual(getattr(task, name), getattr(old, name))
            self.assertEqual(task.connection_preview, {})
            self.assertEqual(list(task.channels.values_list("pk", flat=True)), [channel.pk])
            task.name = "Renamed"
            save_task_configuration(task, {Detection.Kind.TAG: rule})
            item = Detection.objects.get(pk=item_id)
            self.assertEqual((item.generation, item.revision, item.initialized_at, item.rules), (3, 8, now, rule))
            self.assertEqual(ObservedObject.objects.get(pk=observed_id).value, sha)
            self.assertEqual(UpdateEvent.objects.get(pk=event_id).source, source)
            self.assertEqual(Delivery.objects.get(pk=delivery_id).payload["event_id"], str(event_id))

        conditionals = []

        def respond(request):
            conditionals.append(request.headers.get("If-None-Match"))
            return httpx.Response(304)

        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            collector = SourceClient(http)
            for source in cache_keys:
                check_task(prior_rows[source][0].pk, collector)
        self.assertCountEqual(conditionals, ['"github-prior"', '"gitlab-prior"'])
        self.assertEqual(set(RequestCache.objects.values_list("key", flat=True)), set(cache_keys.values()))
        self.assertEqual(ObservedObject.objects.count(), 3)
        self.assertEqual(UpdateEvent.objects.count(), 3)
        self.assertCountEqual(Delivery.objects.values_list("status", flat=True), ["sent", "pending", "retry"])
