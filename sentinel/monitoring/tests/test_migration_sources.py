import hashlib
import json
import uuid
from datetime import timedelta

import httpx
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from sentinel.monitoring.checking import check_task
from sentinel.monitoring.configuration import save_task_configuration
from sentinel.monitoring.github import GitHubClient
from sentinel.monitoring.models import Delivery, Detection, MonitorTask, ObservedObject, RequestCache, UpdateEvent


def old_digest(parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


@override_settings(GITHUB_MIN_REQUEST_INTERVAL=0)
class ExistingGitHubMigrationTests(TransactionTestCase):
    before = ("monitoring", "0001_initial")
    after = ("monitoring", "0013_release_summaries")

    def test_upgrade_preserves_github_business_state_and_conditional_cache(self):
        self.addCleanup(lambda: MigrationExecutor(connection).migrate([self.after]))
        executor = MigrationExecutor(connection)
        executor.migrate([self.before])
        old = executor.loader.project_state([self.before]).apps
        now = timezone.now()
        task = old.get_model("monitoring", "MonitorTask").objects.create(
            name="Existing", owner="team", repo="repo", enabled=True, status="ok", interval_minutes=23,
            check_requested_at=now, request_revision=4, next_check_at=now + timedelta(minutes=23),
            last_checked_at=now, schedule_revision=7,
        )
        paused = old.get_model("monitoring", "MonitorTask").objects.create(
            name="Paused", owner="team", repo="paused", enabled=False, status="paused",
        )
        sha = "a" * 40
        commit = {"sha": sha, "message": "Old HEAD", "url": "", "upstream_at": None}
        release = {"id": 7, "tag": "v1", "title": "", "url": "", "draft": False, "prerelease": False,
                   "upstream_at": None}
        tag = {"name": "v1", "sha": sha}
        records = {
            "commit": ({"branch": "main"}, commit, "commits/heads%2Fmain", commit, sha, sha, {}),
            "release": ({"include_prereleases": False}, {"count": 1, "sample": ["v1"]},
                        "releases?per_page=100", [release], "7", "v1", {"seen_phases": ["published"]}),
            "tag": ({"include": "", "exclude": ""}, {"count": 1, "sample": ["v1"]},
                    "tags?per_page=100", [tag], "v1", sha, {"tag": "v1"}),
        }
        scope = old_digest(["", "", ""])
        original = {}
        for kind, (rules, last_value, endpoint, payload, key, value, details) in records.items():
            item = old.get_model("monitoring", "Detection").objects.create(
                task_id=task.pk, kind=kind, rules=rules, generation=3, revision=6,
                initialized_at=now, last_checked_at=now, last_success_at=now, last_value=last_value,
            )
            object_id = old.get_model("monitoring", "ObservedObject").objects.create(
                detection_id=item.pk, generation=3, key=key, value=value, details=details,
                first_seen_at=now, last_seen_at=now,
            ).pk
            url = f"https://api.github.com/repos/team/repo/{endpoint}"
            cache = old.get_model("monitoring", "RequestCache").objects.create(
                key=old_digest([url, "application/vnd.github+json", "2026-03-10", scope]),
                etag=f'"old-{kind}"', payload=payload,
            )
            original[kind] = (item.pk, object_id, cache.pk)

        event_id = uuid.uuid4()
        old.get_model("monitoring", "UpdateEvent").objects.create(
            id=event_id, detection_id=original["commit"][0], task_name=task.name, repository="team/repo",
            kind="commit", event_type="commit_head_changed", old_value="b" * 40, new_value=sha,
            discovered_at=now,
        )
        original_deliveries = {}
        for index, state in enumerate(("sent", "pending", "retry")):
            channel = old.get_model("monitoring", "WebhookChannel").objects.create(
                name=state, url_env=f"OLD_WEBHOOK_{index}",
            )
            task.channels.add(channel)
            payload = {"event_id": str(event_id), "repository": "team/repo", "event_type": "commit_head_changed"}
            delivery = old.get_model("monitoring", "Delivery").objects.create(
                event_id=event_id, channel_id=channel.pk, status=state, payload=payload,
                attempts=index, next_attempt_at=now + timedelta(minutes=index),
            )
            original_deliveries[delivery.pk] = (channel.pk, state, payload, index, delivery.next_attempt_at)

        MigrationExecutor(connection).migrate([self.after])
        upgraded = MonitorTask.objects.get(pk=task.pk)
        self.assertEqual((upgraded.source, upgraded.status, upgraded.interval_minutes), ("github", "ok", 23))
        self.assertEqual(upgraded.check_requested_at, now)
        self.assertEqual(upgraded.next_check_at, task.next_check_at)
        self.assertEqual((upgraded.request_revision, upgraded.schedule_revision), (4, 7))
        self.assertEqual(MonitorTask.objects.get(pk=paused.pk).source, "github")
        self.assertFalse(MonitorTask.objects.get(pk=paused.pk).enabled)
        self.assertEqual(set(upgraded.channels.values_list("pk", flat=True)),
                         {row[0] for row in original_deliveries.values()})
        event = UpdateEvent.objects.get()
        self.assertEqual((event.pk, event.source, event.repository), (event_id, "github", "team/repo"))

        upgraded.name = "Renamed after upgrade"
        save_task_configuration(upgraded, {kind: record[0] for kind, record in records.items()})
        for kind, (item_id, observed_id, cache_id) in original.items():
            item = Detection.objects.get(pk=item_id)
            self.assertEqual((item.task_id, item.initialized_at, item.generation, item.revision),
                             (upgraded.pk, now, 3, 6))
            self.assertEqual(item.last_value, records[kind][1])
            self.assertEqual(ObservedObject.objects.get(pk=observed_id).detection_id, item_id)
            self.assertEqual(RequestCache.objects.get(pk=cache_id).payload, records[kind][3])

        conditionals = []

        def github_response(request):
            conditionals.append(request.headers.get("If-None-Match"))
            if request.url.path.endswith("/releases"):
                # Release notes use the existing versioned cache key and refresh the legacy payload once.
                return httpx.Response(200, json=[{
                    "id": release["id"], "tag_name": release["tag"], "draft": False, "prerelease": False,
                    "body": "Release notes",
                }])
            return httpx.Response(304)

        with httpx.Client(transport=httpx.MockTransport(github_response)) as client:
            check_task(upgraded.pk, GitHubClient(client))
        self.assertCountEqual(conditionals, ['"old-commit"', None, '"old-tag"'])
        self.assertEqual(UpdateEvent.objects.count(), 1)
        self.assertEqual(set(ObservedObject.objects.values_list("pk", flat=True)),
                         {row[1] for row in original.values()})
        actual_deliveries = {
            row.pk: (row.channel_id, row.status, row.payload, row.attempts, row.next_attempt_at)
            for row in Delivery.objects.all()
        }
        self.assertEqual(actual_deliveries, original_deliveries)
