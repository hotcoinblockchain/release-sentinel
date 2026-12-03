from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

from django.test import TestCase

from sentinel.monitoring.models import CredentialReference, Detection, MonitorTask, ObservedObject, WebhookChannel

from .backup_codec import BackupError
from .backup_tasks import export_task_rows, restore_task_rows
from .models import LLMProvider


class TaskBackupTests(TestCase):
    def test_first_check_option_round_trips_and_legacy_rows_preserve_current_setting(self):
        task = MonitorTask.objects.create(name="Quiet", owner="team", repo="project", notify_on_first_check=False)
        row, = export_task_rows()
        self.assertIs(row["notify_on_first_check"], False)
        legacy = {name: value for name, value in row.items() if name != "notify_on_first_check"}
        self.assertEqual(restore_task_rows([legacy], {}, {}), 0)
        task.refresh_from_db()
        self.assertFalse(task.notify_on_first_check)
        task.delete()
        self.assertEqual(restore_task_rows([row], {}, {}), 1)
        self.assertFalse(MonitorTask.objects.get().notify_on_first_check)
        MonitorTask.objects.all().delete()
        self.assertEqual(restore_task_rows([legacy], {}, {}), 1)
        self.assertTrue(MonitorTask.objects.get().notify_on_first_check)

    def test_release_emphasis_keyword_groups_survive_restore(self):
        provider = LLMProvider.objects.create(name="Summary", alias="gitlab-summary", model="test-model",
                                              base_url="https://llm.example.test/v1")
        task = MonitorTask.objects.create(
            name="Fixture", source="gitlab", gitlab_api_url="https://git.example.test/api/v4",
            gitlab_project="team/project", release_summary_enabled=True, release_summary_provider=provider,
        )
        rules = {"emphasis_enabled": True, "emphasis_keywords": {"mandatory_upgrade": ["Take action"],
                                                                 "breaking_change": []}}
        Detection.objects.create(task=task, kind=Detection.Kind.RELEASE, rules=rules)
        row, = export_task_rows()
        task.delete()
        invalid = deepcopy(row)
        invalid["detections"][0]["rules"]["emphasis_keywords"] = {"not_a_group": ["Bad"]}
        with self.assertRaisesMessage(BackupError, "未知标签"):
            restore_task_rows([invalid], {}, {})
        self.assertEqual(restore_task_rows([row], {}, {}), 1)
        restored = MonitorTask.objects.get()
        self.assertTrue(restored.release_summary_enabled)
        self.assertEqual(restored.release_summary_provider, provider)
        self.assertEqual(restored.detections.get().rules, rules)

    def test_github_release_scan_pages_round_trips_and_rejects_invalid_values(self):
        task = MonitorTask.objects.create(name="Release", owner="team", repo="project")
        Detection.objects.create(task=task, kind=Detection.Kind.RELEASE, rules={"scan_pages": 4})
        row, = export_task_rows()
        task.delete()
        invalid = deepcopy(row)
        invalid["detections"][0]["rules"]["scan_pages"] = 101
        with self.assertRaises(BackupError):
            restore_task_rows([invalid], {}, {})
        self.assertEqual(restore_task_rows([row], {}, {}), 1)
        self.assertEqual(MonitorTask.objects.get().detections.get().rules, {"scan_pages": 4})

    def test_github_release_scan_pages_restore_normalizes_legacy_caps(self):
        task = MonitorTask.objects.create(name="Release", owner="team", repo="project")
        Detection.objects.create(task=task, kind=Detection.Kind.RELEASE, rules={"scan_pages": 100})
        row, = export_task_rows()
        self.assertEqual(row["detections"][0]["rules"]["scan_pages"], 10)
        legacy = deepcopy(row)
        legacy["detections"][0]["rules"]["scan_pages"] = 100
        self.assertEqual(restore_task_rows([legacy], {}, {}), 0)

        task.delete()
        self.assertEqual(restore_task_rows([legacy], {}, {}), 1)
        self.assertEqual(MonitorTask.objects.get().detections.get().rules, {"scan_pages": 10})

    def test_summary_backup_preserves_alias_and_can_restore_a_suspended_provider_link(self):
        provider = LLMProvider.objects.create(name="Summary", alias="summarizer", model="model", enabled=False,
                                              base_url="http://127.0.0.1:8001/v1", encrypted_api_key="not-exported")
        task = MonitorTask.objects.create(name="Release", owner="team", repo="project", release_summary_enabled=True,
                                          release_summary_provider=provider)
        Detection.objects.create(task=task, kind=Detection.Kind.RELEASE)
        row, = export_task_rows()
        self.assertEqual(row["release_summary"], {"enabled": True, "provider": "summarizer"})
        self.assertNotIn("not-exported", str(row))
        self.assertEqual(restore_task_rows([row], {}, {}), 0)
        task.delete()
        self.assertEqual(restore_task_rows([row], {}, {}), 1)
        restored = MonitorTask.objects.get()
        self.assertFalse(restored.enabled)
        self.assertTrue(restored.release_summary_enabled)
        self.assertEqual(restored.release_summary_provider, provider)

    def test_round_trip_preserves_all_configurations_and_restores_paused_without_execution_state(self):
        now = datetime(2026, 11, 26, 2, tzinfo=UTC)
        credentials = {
            alias: CredentialReference.objects.create(alias=alias, kind=kind)
            for alias, kind in (("api", "token"), ("account", "account"), ("ssh", "ssh_key"))
        }
        channel = WebhookChannel.objects.create(name="Sink", alias="sink", enabled=False)
        channels = {channel.alias: channel}
        github = MonitorTask.objects.create(
            name="GitHub", owner="team", repo="project", token_credential=credentials["api"], token_env="OLD_TOKEN",
            git_remote_url="https://git.example.test/legacy.git", last_checked_at=now, check_requested_at=now,
            failure_alerts_enabled=True, failure_threshold=7,
        )
        github.channels.add(channel)
        github_detection = Detection.objects.create(
            task=github, kind=Detection.Kind.COMMIT, rules={"branch": "release/stable"}, last_success_at=now,
            initialized_at=now, last_value={"sha": "previous"}, generation=5,
        )
        Detection.objects.create(
            task=github, kind=Detection.Kind.VERSION, enabled=False, rules={
                "pattern": r"(?P<version>\d+)", "strategy": "all", "entry_type": "file",
            },
        )
        ObservedObject.objects.create(
            detection=github_detection, generation=5, key="previous", value="old", first_seen_at=now, last_seen_at=now,
        )
        gitlab = MonitorTask.objects.create(
            name="GitLab", source="gitlab", gitlab_api_url="https://gitlab.example.test/api/v4", gitlab_project="team/repo",
        )
        Detection.objects.create(task=gitlab, kind=Detection.Kind.TAG, rules={"include": "v*"})
        Detection.objects.create(
            task=gitlab, kind=Detection.Kind.RELEASE, enabled=False, rules={"include_prereleases": True},
        )
        MonitorTask.objects.create(
            name="Generic Git", source="git", git_remote_url="https://git.example.test/team/repo.git",
            git_auth="https_token", git_username_credential=credentials["account"], ssh_key_credential=credentials["ssh"],
        )
        MonitorTask.objects.create(name="Web without detection", source="web", web_url="https://example.test/releases")
        directory = MonitorTask.objects.create(name="Directory", source="directory", web_url="https://example.test/")
        Detection.objects.create(
            task=directory, kind=Detection.Kind.VERSION, rules={"pattern": r"(?P<version>\d+)", "entry_type": "file"},
        )

        rows = export_task_rows()
        self.assertEqual(restore_task_rows(rows, credentials, channels), 0)
        github.refresh_from_db()
        self.assertTrue(github.enabled)
        self.assertEqual(github.last_checked_at, now)
        self.assertEqual(github.check_requested_at, now)
        self.assertNotIn("enabled", rows[0])
        self.assertNotIn("last_checked_at", rows[0])

        MonitorTask.objects.all().delete()
        self.assertEqual(restore_task_rows(rows, credentials, channels), 5)
        self.assertEqual(export_task_rows(), rows)
        self.assertEqual(restore_task_rows(rows, credentials, channels), 0)
        self.assertFalse(MonitorTask.objects.exclude(enabled=False, status=MonitorTask.Status.PAUSED).exists())
        self.assertFalse(MonitorTask.objects.filter(check_requested_at__isnull=False).exists())
        self.assertFalse(Detection.objects.exclude(generation=1, initialized_at__isnull=True).exists())
        self.assertFalse(ObservedObject.objects.exists())
        self.assertFalse(MonitorTask.objects.get(name="Web without detection").detections.exists())

    def test_invalid_identity_reference_and_rules_reject_a_batch(self):
        task = MonitorTask.objects.create(name="Fixture", owner="team", repo="project")
        Detection.objects.create(task=task, kind=Detection.Kind.COMMIT, rules={"branch": "main"})
        row, = export_task_rows()
        MonitorTask.objects.all().delete()
        credentials = {"wrong-kind": CredentialReference.objects.create(alias="wrong-kind", kind="ssh_key")}

        for changed in (
            {"config_id": "invalid-uuid"}, {"interval_minutes": True}, {"token_credential": "wrong-kind"},
            {"channels": ["undeclared"]}, {"enabled": True},
            {"detections": [{"kind": "commit", "enabled": True, "rules": {"branch": ".."}}]},
            {"detections": [{"kind": "version", "enabled": True, "rules": {}}]},
        ):
            with self.subTest(changed=changed), self.assertRaises(BackupError):
                restore_task_rows([{**row, **changed}], credentials, {})
        with self.assertRaisesRegex(BackupError, "重复"):
            restore_task_rows([row, deepcopy(row)], credentials, {})
        self.assertFalse(MonitorTask.objects.exists())

    def test_conflict_never_updates_existing_or_creates_earlier_rows(self):
        MonitorTask.objects.create(name="Fixture", owner="team", repo="project")
        row, = export_task_rows()
        new = {**row, "config_id": str(uuid4()), "name": "New"}
        conflicting = {**row, "name": "Conflicting"}

        with self.assertRaisesRegex(BackupError, "不一致"):
            restore_task_rows([new, conflicting], {}, {})

        self.assertEqual(list(MonitorTask.objects.values_list("name", flat=True)), ["Fixture"])
