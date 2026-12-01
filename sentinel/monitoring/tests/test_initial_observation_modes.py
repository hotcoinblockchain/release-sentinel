from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import httpx
from django.test import TestCase

from ..checking import check_task
from ..configuration import save_task_configuration
from ..models import Detection, MonitorTask, ObservedObject, UpdateEvent
from ..sources import SourceClient
from ..web_versions import extract_versions


class InitialObservationModeTests(TestCase):
    def test_gitlab_uses_released_time_filters_and_stable_tiebreaker(self):
        now = datetime(2026, 11, 30, 12, tzinfo=UTC)
        task = MonitorTask(
            name="GitLab release", source="gitlab", gitlab_api_url="https://gitlab.example/api/v4",
            gitlab_project="group/project",
        )
        save_task_configuration(task, {"release": {"include": "v*", "exclude": "*-rc*"}})
        releases = [
            ("v5", now + timedelta(hours=1)),
            ("v2", now - timedelta(hours=1)),
            ("v3", now - timedelta(hours=1)),
            ("v99", now - timedelta(days=5)),
            ("v4-rc1", now),
            ("nightly", now),
        ]

        def respond(request):
            self.assertEqual(request.url.raw_path, b"/api/v4/projects/group%2Fproject/releases?per_page=100")
            if request.headers.get("If-None-Match") == '"releases"':
                return httpx.Response(304)
            return httpx.Response(200, json=[
                {"tag_name": tag, "released_at": at.isoformat(), "_links": {"self": f"https://gitlab.example/{tag}"}}
                for tag, at in releases
            ], headers={"ETag": '"releases"'})

        with httpx.Client(transport=httpx.MockTransport(respond)) as http, patch(
            "sentinel.monitoring.checking.timezone.now", return_value=now,
        ) as clock:
            check_task(task.pk, SourceClient(http))
            current = UpdateEvent.objects.get()
            self.assertEqual((current.event_type, current.old_value, current.new_value), ("initial_observation", "", "v3"))
            self.assertEqual(current.upstream_at, now - timedelta(hours=1))
            self.assertEqual(current.url, "https://gitlab.example/v3")
            self.assertCountEqual(ObservedObject.objects.values_list("key", flat=True), ["v2", "v3", "v5", "v99"])
            clock.return_value = now + timedelta(hours=1)
            check_task(task.pk, SourceClient(http))
            check_task(task.pk, SourceClient(http))

        scheduled = UpdateEvent.objects.get(new_value="v5")
        self.assertEqual(scheduled.event_type, "release_published")
        self.assertEqual(UpdateEvent.objects.count(), 2)

    def test_commit_in_each_git_source_reports_the_current_branch_once(self):
        source_configs = {
            "github": {"owner": "group", "repo": "project"},
            "gitlab": {"gitlab_api_url": "https://gitlab.example/api/v4", "gitlab_project": "group/project"},
            "git": {"git_remote_url": "https://git.example/group/project.git"},
        }
        branch, first_sha, next_sha = "stable", "a" * 40, "b" * 40
        for source, config in source_configs.items():
            with self.subTest(source=source):
                task = MonitorTask(name=source, source=source, **config)
                save_task_configuration(task, {"commit": {"branch": branch}})
                end = {
                    "sha": first_sha, "message": "Branch head", "upstream_at": None,
                    "url": "https://git.example/group/project/commits/stable",
                }

                def scan(snapshot, item):
                    self.assertEqual(item.rules["branch"], branch)
                    return end.copy()

                collector = Mock()
                collector.scan.side_effect = scan
                check_task(task.pk, collector)
                check_task(task.pk, collector)
                end["sha"] = next_sha
                check_task(task.pk, collector)

                events = UpdateEvent.objects.filter(detection__task=task)
                self.assertCountEqual(events.values_list("event_type", "old_value", "new_value"), [
                    ("initial_observation", "", first_sha), ("commit_head_changed", first_sha, next_sha),
                ])
                self.assertEqual(events.get(event_type="initial_observation").details["branch"], branch)

    def test_web_single_and_directory_max_use_the_extractor_selected_version(self):
        cases = (
            ("web", "single", r"Current: (?P<version>[0-9.]+)", "Current: 1.9", "1.9"),
            ("directory", "max", r"tool-(?P<version>[0-9.]+)\.zip",
             '<a href="tool-1.10.zip">Latest</a><a href="tool-1.9.zip">Older</a>', "1.10"),
        )
        for source, strategy, pattern, content, version in cases:
            with self.subTest(source=source, strategy=strategy):
                task = MonitorTask(name=source, source=source, web_url="https://example.test/download/")
                save_task_configuration(task, {"version": {"pattern": pattern, "strategy": strategy}})
                collector = Mock()
                collector.scan.side_effect = lambda snapshot, item: extract_versions(
                    content, snapshot.web_url, snapshot.source, item.rules,
                )
                check_task(task.pk, collector)
                check_task(task.pk, collector)

                ev = UpdateEvent.objects.get(detection__task=task)
                self.assertEqual((ev.event_type, ev.old_value, ev.new_value), ("initial_observation", "", version))
                self.assertEqual(task.detections.get().last_value["version"], version)

    def test_empty_web_selection_consumes_first_check_before_regular_discovery(self):
        task = MonitorTask(name="Website", source="web", web_url="https://example.test/download/")
        save_task_configuration(task, {"version": {
            "pattern": r"Current: (?P<version>[0-9.]+)", "strategy": "single", "include": "1.*",
        }})
        collector = Mock()
        content = "Current: 2.0"
        collector.scan.side_effect = lambda snapshot, item: extract_versions(
            content, snapshot.web_url, snapshot.source, item.rules,
        )
        check_task(task.pk, collector)
        self.assertTrue(task.detections.get().first_check_completed)
        self.assertFalse(UpdateEvent.objects.exists())

        content = "Current: 1.0"
        check_task(task.pk, collector)
        ev = UpdateEvent.objects.get()
        self.assertEqual((ev.event_type, ev.old_value, ev.new_value), ("version_discovered", "", "1.0"))

    def test_registry_single_values_notify_once_and_new_version_collection_is_silent(self):
        scenarios = (
            ("docker", "library/nginx", {"mode": "digest", "tag": "stable"}),
            ("npm", "example-widget", {"mode": "dist_tag", "tag": "stable"}),
            ("pypi", "example-widget", {"mode": "new"}),
        )
        current = "a"
        versions = ["1.0.0"]

        def respond(request):
            if request.url.host == "registry-1.docker.io":
                self.assertEqual(request.method, "HEAD")
                self.assertTrue(request.url.path.endswith("/manifests/stable"))
                return httpx.Response(200, headers={
                    "Docker-Content-Digest": "sha256:" + current * 64,
                    "Content-Type": "application/vnd.oci.image.index.v1+json",
                })
            if request.url.host == "registry.npmjs.org":
                return httpx.Response(200, json={
                    "versions": {version: {} for version in versions}, "dist-tags": {"stable": versions[-1]},
                })
            self.assertEqual(request.url.host, "pypi.org")
            return httpx.Response(200, json={
                "versions": versions, "files": [{"filename": f"example_widget-{version}.tar.gz"} for version in versions],
            })

        tasks = []
        for source, target, rules in scenarios:
            task = MonitorTask(name=source, source=source, registry_target=target)
            save_task_configuration(task, {Detection.Kind.VERSION: rules})
            tasks.append(task)
        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            for _ in range(2):
                for task in tasks:
                    check_task(task.pk, SourceClient(http))
            self.assertCountEqual(UpdateEvent.objects.values_list("source", "event_type", "new_value"), [
                ("docker", "initial_observation", "sha256:" + "a" * 64),
                ("npm", "initial_observation", "1.0.0"),
            ])
            self.assertEqual(ObservedObject.objects.get(detection__task=tasks[-1]).value, "1.0.0")
            current = "b"
            versions.append("2.0.0")
            for task in tasks:
                check_task(task.pk, SourceClient(http))

        self.assertCountEqual(UpdateEvent.objects.exclude(event_type="initial_observation").values_list(
            "source", "event_type", "new_value",
        ), [
            ("docker", "image_digest_changed", "sha256:" + "b" * 64),
            ("npm", "dist_tag_changed", "2.0.0"),
            ("pypi", "version_discovered", "2.0.0"),
        ])
