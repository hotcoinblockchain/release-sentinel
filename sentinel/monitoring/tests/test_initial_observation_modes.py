from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import httpx
from django.test import TestCase

from ..checking import check_task
from ..configuration import save_task_configuration
from ..models import Delivery, Detection, MonitorTask, ObservedObject, UpdateEvent, WebhookChannel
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

    def test_git_tag_collections_notify_one_version_and_keep_the_full_baseline(self):
        source_configs = {
            "github": {"owner": "group", "repo": "project"},
            "gitlab": {"gitlab_api_url": "https://gitlab.example/api/v4", "gitlab_project": "group/project"},
            "git": {"git_remote_url": "https://git.example/group/project.git"},
        }
        for source, config in source_configs.items():
            with self.subTest(source=source):
                task = MonitorTask(name=source, source=source, **config)
                save_task_configuration(task, {"tag": {"exclude": "*-debug"}})
                task.channels.add(WebhookChannel.objects.create(name=source))
                sha = "a" * 40
                names = ["stable", "v1.10.0", "v1.9.0", "v9.0.0-debug"]
                collector = Mock()
                collector.scan.side_effect = lambda *_: [
                    {"name": name, "sha": sha, "url": f"https://git.example/tag/{name}"} for name in names
                ]
                events = UpdateEvent.objects.filter(detection__task=task)
                check_task(task.pk, collector)
                first = events.get()
                self.assertEqual((first.event_type, first.new_value, first.details["sha"]),
                                 (UpdateEvent.Type.INITIAL_OBSERVATION, "v1.10.0", sha))
                objects = ObservedObject.objects.filter(detection__task=task)
                self.assertCountEqual(objects.values_list("key", flat=True), names[:-1])
                self.assertEqual(objects.get(key="v1.10.0").value, sha)
                self.assertEqual(first.url, (
                    "https://github.com/group/project/tree/v1.10.0" if source == "github"
                    else "https://git.example/tag/v1.10.0"
                ))
                self.assertEqual(Delivery.objects.get(event=first).payload["new_value"], "v1.10.0")

                check_task(task.pk, collector)
                self.assertEqual(events.count(), 1)
                names.append("channel-next")
                check_task(task.pk, collector)
                later = events.get(event_type=UpdateEvent.Type.TAG_CREATED)
                self.assertEqual((later.details["tag"], later.new_value), ("channel-next", sha))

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

    def test_docker_new_tags_report_one_current_version_after_a_complete_scan(self):
        task = MonitorTask(name="nginx", source="docker", registry_target="library/nginx")
        save_task_configuration(task, {"version": {"mode": "new", "include": "v*", "exclude": "*-debug"}})
        receiver = WebhookChannel.objects.create(name="Receiver")
        disabled = WebhookChannel.objects.create(name="Disabled", enabled=False)
        task.channels.add(receiver, disabled)
        path = "/v2/library/nginx/tags/list"
        first_page = ["latest", "99.0.0", "v99.0.0-debug", "v2.9.0", "v2.10"]
        second_page = ["v2.10.0-alpine", "v2.10.0", "v2.10.0-rc.1", "v2.9.99"]
        second_page_fails = True
        responses = []

        def respond(request):
            self.assertEqual((request.method, request.url.host, request.url.path), ("GET", "registry-1.docker.io", path))
            cursor = request.url.params.get("last")
            self.assertIn(cursor, (None, "v2.10"))
            values = second_page if cursor else first_page
            etag = f'"{len(values)}-{cursor}"'
            headers = {"ETag": etag}
            if not cursor:
                headers["Link"] = f'<{path}?n=100&last=v2.10>; rel="next"'
            if cursor and second_page_fails:
                response = httpx.Response(503)
            elif request.headers.get("If-None-Match") == etag:
                response = httpx.Response(304, headers=headers)
            else:
                response = httpx.Response(200, json={"name": "library/nginx", "tags": values}, headers=headers)
            responses.append(response.status_code)
            return response

        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            collector = SourceClient(http)
            check_task(task.pk, collector)
            self.assertFalse(task.detections.get().first_check_completed)
            self.assertFalse(ObservedObject.objects.exists())
            self.assertFalse(UpdateEvent.objects.exists())

            second_page_fails = False
            check_task(task.pk, collector)
            observation = UpdateEvent.objects.get()
            self.assertEqual((observation.event_type, observation.old_value, observation.new_value),
                             (UpdateEvent.Type.INITIAL_OBSERVATION, "", "v2.10.0"))
            self.assertEqual(observation.url, "https://hub.docker.com/_/nginx/tags?name=v2.10.0")
            self.assertTrue(task.detections.get().first_check_completed)
            self.assertCountEqual(ObservedObject.objects.values_list("key", flat=True),
                                  ["v2.9.0", "v2.10", *second_page])
            self.assertEqual(Delivery.objects.get(event=observation).channel, receiver)

            check_task(task.pk, collector)
            self.assertEqual(UpdateEvent.objects.count(), 1)
            second_page.append("v2.11.0")
            check_task(task.pk, collector)

        self.assertEqual(responses, [200, 503, 304, 200, 304, 304, 304, 200])
        self.assertCountEqual(UpdateEvent.objects.values_list("event_type", "new_value"), [
            (UpdateEvent.Type.INITIAL_OBSERVATION, "v2.10.0"), (UpdateEvent.Type.TAG_CREATED, "v2.11.0"),
        ])
        self.assertEqual(Delivery.objects.count(), 2)

    def test_docker_new_tags_compare_versions_with_image_variant_suffixes(self):
        task = MonitorTask.objects.create(name="nginx", source="docker", registry_target="library/nginx")
        Detection.objects.create(task=task, kind=Detection.Kind.VERSION, rules={"mode": "new", "include": "*-alpine"})
        with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={
            "name": "library/nginx", "tags": ["latest", "v1.9.0-alpine", "v1.10.0-rc.1-alpine", "v1.10.0-alpine"],
        }))) as http:
            check_task(task.pk, SourceClient(http))

        observation = UpdateEvent.objects.get()
        self.assertEqual((observation.event_type, observation.new_value), ("initial_observation", "v1.10.0-alpine"))

    def test_docker_new_tag_mode_skips_aliases_for_initial_notification_and_respects_switch(self):
        cases = ((True, ["latest", "stable"]), (False, ["v1.0.0"]))
        for notify_on_first_check, tags in cases:
            with self.subTest(notify_on_first_check=notify_on_first_check):
                task = MonitorTask(
                    name="nginx", source="docker", registry_target="library/nginx",
                    notify_on_first_check=notify_on_first_check,
                )
                save_task_configuration(task, {"version": {"mode": "new"}})
                events = UpdateEvent.objects.filter(detection__task=task)
                with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={
                    "name": "library/nginx", "tags": tags,
                }))) as http:
                    collector = SourceClient(http)
                    check_task(task.pk, collector)
                    self.assertTrue(task.detections.get().first_check_completed)
                    self.assertFalse(events.exists())
                    self.assertCountEqual(ObservedObject.objects.filter(detection__task=task)
                                          .values_list("key", flat=True), tags)
                    tags.append("v2.0.0")
                    check_task(task.pk, collector)
                later = events.get()
                self.assertEqual((later.event_type, later.new_value), (UpdateEvent.Type.TAG_CREATED, "v2.0.0"))

    def test_registry_single_values_and_version_collections_notify_once(self):
        scenarios = (
            ("docker", "library/nginx", {"mode": "digest", "tag": "stable"}),
            ("npm", "example-widget", {"mode": "dist_tag", "tag": "stable"}),
            ("pypi", "example-widget", {"mode": "new"}),
            ("npm", "example-widget", {"mode": "new"}),
            ("maven", "example-widget", {"mode": "new"}),
        )
        current = "a"
        versions = ["1.10.0", "1.9.0"]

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
            if request.url.host == "repo.maven.apache.org":
                entries = "".join(f"<version>{version}</version>" for version in versions)
                return httpx.Response(200, text=(
                    "<metadata><versioning><release>1.10.0</release>"
                    f"<versions>{entries}</versions></versioning></metadata>"
                ))
            self.assertEqual(request.url.host, "pypi.org")
            return httpx.Response(200, json={
                "versions": versions, "files": [{"filename": f"example_widget-{version}.tar.gz"} for version in versions],
            })

        tasks = []
        for source, target, rules in scenarios:
            task = MonitorTask(name=source, source=source, registry_target=target,
                               maven_group="org.example" if source == "maven" else "")
            save_task_configuration(task, {Detection.Kind.VERSION: rules})
            tasks.append(task)
        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            for _ in range(2):
                for task in tasks:
                    check_task(task.pk, SourceClient(http))
            self.assertCountEqual(UpdateEvent.objects.values_list("source", "event_type", "new_value"), [
                ("docker", "initial_observation", "sha256:" + "a" * 64),
                ("npm", "initial_observation", "1.9.0"),
                ("pypi", "initial_observation", "1.10.0"),
                ("npm", "initial_observation", "1.10.0"),
                ("maven", "initial_observation", "1.10.0"),
            ])
            for task in tasks[2:]:
                self.assertCountEqual(ObservedObject.objects.filter(detection__task=task)
                                      .values_list("value", flat=True), versions)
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
            ("npm", "version_discovered", "2.0.0"),
            ("maven", "version_discovered", "2.0.0"),
        ])
