import json
import os
from unittest.mock import patch
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from sentinel.system_settings.models import LLMProvider

from ..admin import MonitorTaskForm
from ..configuration import save_task_configuration, set_default_channel
from ..models import CredentialReference, Delivery, Detection, MonitorTask, UpdateEvent, WebhookChannel
from ..task_config_io import TaskConfigError, apply_task_configs, export_task_configs, parse_task_configs, prepare_task_configs


def config(source="github", *, label="", target=None, detections=None, channels=None):
    return {
        "format_version": 1,
        "tasks": [{
            "config_id": str(uuid4()), "name": label or source, "source": source, "interval_minutes": 12,
            "failure_alerts_enabled": True, "failure_threshold": 4, "channels": channels or [],
            "target": target if target is not None else {"owner": "example", "repo": "package"},
            "detections": detections if detections is not None else {"commit": {"branch": "release/1.x"}},
        }],
    }


class TaskConfigTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.hook = WebhookChannel.objects.create(name="Channel", alias="monitor-updates", url_env="IMPORT_HOOK")
        cls.token = CredentialReference.objects.create(
            alias="project-access", kind=CredentialReference.Kind.TOKEN, env_name="IMPORT_TOKEN",
        )

    def test_portable_round_trip_for_all_sources_and_old_env_references(self):
        documents = [
            config(target={"owner": "example", "repo": "pkg", "token_credential": self.token.alias}, channels=[self.hook.alias]),
            config("gitlab", target={"gitlab_api_url": "https://git.example.test/prefix", "gitlab_project": "group/sub/pkg",
                                     "token_env": "LEGACY_GITLAB_TOKEN"},
                   detections={"commit": {"branch": "release/1.x"}, "release": {"exclude": "*-rc*"}, "tag": {}}),
            config("git", target={"git_remote_url": "ssh://git@git.example.test/group/pkg.git", "git_auth": "ssh_key",
                                  "ssh_key_env": "LEGACY_SSH_KEY"}, detections={"tag": {"include": "v*"}}),
            config("web", target={"web_url": "https://downloads.example.test/releases.html"},
                   detections={"version": {"pattern": r"current (?P<version>\d+\.\d+)", "strategy": "single"}}),
            config("directory", target={"web_url": "https://downloads.example.test/packages/"},
                   detections={"version": {"pattern": r"^pkg-(?P<version>\d+\.\d+)", "strategy": "all", "entry_type": "file"}}),
            config("docker", target={"registry_target": "nginx"}, detections={"version": {"mode": "digest", "tag": "latest"}}),
            config("pypi", target={"registry_target": "Example_Code"}, detections={"version": {"include_yanked": True}}),
            config("npm", target={"registry_target": "@example/pkg", "registry_url": "https://registry.example.test/npm",
                                  "registry_auth": "token"}, detections={"version": {"mode": "dist_tag", "tag": "beta"}}),
            config("maven", target={"maven_group": "org.example", "registry_target": "package"},
                   detections={"version": {"exclude": "*-beta*"}}),
        ]
        raw = json.dumps({"format_version": 1, "tasks": [document["tasks"][0] for document in documents]})
        self.assertEqual(len(prepare_task_configs(raw, MonitorTaskForm)), len(documents))
        self.assertFalse(MonitorTask.objects.exists())
        self.assertFalse(Detection.objects.exists())
        self.assertEqual(apply_task_configs(raw, MonitorTaskForm), len(documents))
        self.assertFalse(MonitorTask.objects.exclude(enabled=False, status=MonitorTask.Status.PAUSED).exists())
        self.assertFalse(Detection.objects.filter(initialized_at__isnull=False).exists())

        task = MonitorTask.objects.get(source=MonitorTask.Source.GITHUB)
        task.check_requested_at = timezone.now()
        task.token_env = "OLD_ENV_WITH_ALIAS"
        task.save(update_fields=["check_requested_at", "token_env"])
        task.detections.filter(kind=Detection.Kind.COMMIT).update(initialized_at=timezone.now(), last_value={"sha": "state"})
        Detection.objects.create(task=task, enabled=False, kind=Detection.Kind.RELEASE, rules={"include_prereleases": True})
        with patch.dict(os.environ, {"IMPORT_TOKEN": "fixture-secret-123", "IMPORT_HOOK": "https://test.invalid/secret-456"}):
            exported = export_task_configs(MonitorTask.objects.all())

        rows = {row["source"]: row for row in parse_task_configs(exported)}
        self.assertEqual(set(rows), set(MonitorTask.Source.values))
        self.assertEqual(rows["github"]["target"]["token_credential"], self.token.alias)
        self.assertNotIn("token_env", rows["github"]["target"])
        self.assertNotIn("release", rows["github"]["detections"])
        self.assertEqual(rows["github"]["channels"], [self.hook.alias])
        self.assertEqual(rows["gitlab"]["target"]["token_env"], "LEGACY_GITLAB_TOKEN")
        self.assertEqual(rows["gitlab"]["target"]["gitlab_api_url"], "https://git.example.test/prefix/api/v4")
        self.assertEqual(rows["git"]["target"]["ssh_key_env"], "LEGACY_SSH_KEY")
        self.assertEqual(rows["directory"]["detections"]["version"]["entry_type"], "file")
        self.assertEqual(rows["docker"]["target"]["registry_target"], "library/nginx")
        self.assertEqual(rows["pypi"]["target"]["registry_target"], "example-code")
        self.assertEqual(rows["npm"]["target"]["registry_url"], "https://registry.example.test/npm/")
        self.assertEqual(rows["npm"]["target"]["registry_auth"], "token")
        self.assertEqual(rows["npm"]["detections"]["version"], {"mode": "dist_tag", "tag": "beta"})
        self.assertEqual(rows["maven"]["target"]["maven_group"], "org.example")
        self.assertEqual(UUID(rows["github"]["config_id"]), task.config_id)
        for excluded in ("fixture-secret-123", "secret-456", "OLD_ENV_WITH_ALIAS", '"initialized_at"',
                         '"last_value"', '"check_requested_at"', '"enabled"', '"id"'):
            with self.subTest(excluded=excluded):
                self.assertNotIn(excluded, exported.decode("utf-8"))
        # Simulate a destination database with the same reusable aliases and different tasks.
        for existing in MonitorTask.objects.all():
            MonitorTask.objects.filter(pk=existing.pk).update(config_id=uuid4())
        imported_again = prepare_task_configs(exported, MonitorTaskForm)
        self.assertCountEqual([plan.task.source for plan in imported_again], MonitorTask.Source.values)
        self.assertFalse(UpdateEvent.objects.exists())
        self.assertFalse(Delivery.objects.exists())

    def test_duplicate_ids_wrong_references_and_unknown_state_are_rejected(self):
        doc = config(channels=[self.hook.alias])
        row = doc["tasks"][0]
        stacked = {**doc, "tasks": [row, {**row, "name": "Duplicate"}]}
        with self.assertRaisesMessage(TaskConfigError, "config_id 在文件中重复"):
            apply_task_configs(json.dumps(stacked), MonitorTaskForm)
        self.assertFalse(MonitorTask.objects.exists())
        for update, message in (
            ({"channels": ["no-channel"]}, "通道别名不存在或不唯一"),
            ({"target": {**row["target"], "token_credential": "no-credential"}}, "凭据引用字段 token_credential"),
            ({"last_value": "hidden-fixture-secret"}, "不支持的配置字段"),
            ({"detections": {"commit": {"branch": "HEAD"}}}, "字段校验失败"),
        ):
            with self.subTest(update=update), self.assertRaisesMessage(TaskConfigError, message):
                apply_task_configs(json.dumps({**doc, "tasks": [{**row, **update}]}), MonitorTaskForm)
        with self.assertRaisesMessage(TaskConfigError, "JSON 包含重复字段"):
            parse_task_configs('{"format_version":1,"format_version":1,"tasks":[]}')
        self.assertFalse(MonitorTask.objects.exists())
        raw = json.dumps(doc)
        apply_task_configs(raw, MonitorTaskForm)
        with self.assertRaisesMessage(TaskConfigError, "config_id 已存在"):
            apply_task_configs(raw, MonitorTaskForm)
        self.assertEqual(MonitorTask.objects.count(), 1)

    def test_first_check_option_is_portable_and_defaults_on_for_legacy_imports(self):
        document = config(label="Default")
        legacy, = document["tasks"]
        rules = {"release": {"include": "v1.*", "exclude": "*-rc*"}}
        explicit = {**legacy, "config_id": str(uuid4()), "name": "Quiet", "notify_on_first_check": False,
                    "detections": rules}
        document["tasks"].append(explicit)
        self.assertEqual(apply_task_configs(json.dumps(document), MonitorTaskForm), 2)
        rows = parse_task_configs(export_task_configs(MonitorTask.objects.all()))
        self.assertEqual({row["name"]: row["notify_on_first_check"] for row in rows}, {"Default": True, "Quiet": False})
        quiet = next(row for row in rows if row["name"] == "Quiet")
        self.assertEqual({key: quiet["detections"]["release"][key] for key in rules["release"]}, rules["release"])
        self.assertFalse(Detection.objects.filter(first_check_completed=True).exists())
        bad = {**explicit, "config_id": str(uuid4()), "notify_on_first_check": "false"}
        with self.assertRaisesMessage(TaskConfigError, "字段 notify_on_first_check 类型不正确"):
            prepare_task_configs(json.dumps({**document, "tasks": [bad]}), MonitorTaskForm)

    def test_release_emphasis_is_portable_and_rejects_unknown_groups(self):
        rules = {"emphasis_enabled": True, "emphasis_keywords": {"breaking_change": [], "funds_risk": ["New term"]}}
        target = {"gitlab_project": "team/project"}
        invalid = config("gitlab", target=target, detections={"release": {**rules, "emphasis_keywords": {"unknown": []}}})
        with self.assertRaisesMessage(TaskConfigError, "未知标签"):
            apply_task_configs(json.dumps(invalid), MonitorTaskForm)
        self.assertEqual(apply_task_configs(json.dumps(config("gitlab", target=target, detections={"release": rules})),
                                            MonitorTaskForm), 1)
        exported, = parse_task_configs(export_task_configs(MonitorTask.objects.all()))
        self.assertEqual({key: exported["detections"]["release"][key] for key in rules}, rules)

    def test_github_release_scan_pages_is_portable_and_rejects_invalid_values(self):
        source = config(label="Default", detections={"release": {}})
        for invalid in ("4", False, 0, 11, 100):
            with self.subTest(invalid=invalid), self.assertRaises(TaskConfigError):
                invalid_config = config(detections={"release": {"scan_pages": invalid}})
                prepare_task_configs(json.dumps(invalid_config), MonitorTaskForm)
        explicit, = config(label="Wide", detections={"release": {"scan_pages": 7}})["tasks"]
        source["tasks"].append(explicit)
        self.assertEqual(apply_task_configs(json.dumps(source), MonitorTaskForm), 2)
        rows = parse_task_configs(export_task_configs(MonitorTask.objects.all()))
        self.assertEqual({row["name"]: row["detections"]["release"]["scan_pages"] for row in rows},
                         {"Default": 3, "Wide": 7})

        Detection.objects.filter(task__name="Wide").update(rules={"scan_pages": 100})
        exported, = parse_task_configs(export_task_configs(MonitorTask.objects.filter(name="Wide")))
        self.assertEqual(exported["detections"]["release"]["scan_pages"], 10)

    def test_release_summary_import_validates_alias_and_exports_only_the_reference(self):
        provider = LLMProvider.objects.create(
            name="Summary", alias="local-llm", base_url="http://127.0.0.1:8001/v1", model="local-model",
            encrypted_api_key="sensitive-fixture",
        )
        document = config(detections={"release": {}})
        row = document["tasks"][0]
        row["release_summary"] = {"enabled": True, "provider": provider.alias}
        raw = json.dumps(document)
        self.assertEqual(prepare_task_configs(raw, MonitorTaskForm)[0].task.release_summary_provider_id, provider.pk)
        self.assertFalse(MonitorTask.objects.exists())
        self.assertEqual(apply_task_configs(raw, MonitorTaskForm), 1)
        task = MonitorTask.objects.get()
        self.assertFalse(task.enabled)
        self.assertTrue(task.release_summary_enabled)
        self.assertEqual(task.release_summary_provider, provider)
        exported = export_task_configs(MonitorTask.objects.all())
        self.assertEqual(parse_task_configs(exported)[0]["release_summary"], row["release_summary"])
        self.assertNotIn(b"sensitive-fixture", exported)
        self.assertNotIn(provider.base_url.encode(), exported)
        row["config_id"] = str(uuid4())
        provider.enabled = False
        provider.save(update_fields=["enabled"])
        with self.assertRaisesMessage(TaskConfigError, "LLM 接入配置"):
            prepare_task_configs(json.dumps(document), MonitorTaskForm)
        self.assertEqual(MonitorTask.objects.count(), 1)

    def test_notification_aliases_are_portable_and_never_pick_up_the_destination_default(self):
        set_default_channel(self.hook.pk)
        named = WebhookChannel.objects.create(name="Selected channel", alias="selected", url_env="IMPORT_SELECTED")
        paused = WebhookChannel.objects.create(
            name="Paused channel", alias="paused-channel", url_env="IMPORT_PAUSED", enabled=False,
        )
        explicit = config(label="Explicit", channels=[named.alias, paused.alias])["tasks"][0]
        empty = config(label="Empty")["tasks"][0]
        legacy = config(label="Missing field")["tasks"][0]
        del legacy["channels"]
        raw = json.dumps({"format_version": 1, "tasks": [explicit, empty, legacy]})

        self.assertEqual(apply_task_configs(raw, MonitorTaskForm), 3)
        rows = parse_task_configs(export_task_configs(MonitorTask.objects.all()))
        self.assertEqual(
            {row["name"]: row["channels"] for row in rows},
            {"Explicit": [paused.alias, named.alias], "Empty": [], "Missing field": []},
        )

    def test_transaction_rolls_back_after_later_save_conflict(self):
        documents = [config(label="First"), config(label="Second")]
        raw = json.dumps({"format_version": 1, "tasks": [doc["tasks"][0] for doc in documents]})

        def save(task, rules):
            if task.name == "Second":
                raise IntegrityError
            save_task_configuration(task, rules)
            self.assertEqual(MonitorTask.objects.count(), 1)

        with patch("sentinel.monitoring.task_config_io.save_task_configuration", side_effect=save):
            with self.assertRaisesMessage(TaskConfigError, "整批未写入"):
                apply_task_configs(raw, MonitorTaskForm)
        self.assertFalse(MonitorTask.objects.exists())
        self.assertFalse(Detection.objects.exists())


class TaskConfigAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user_model = get_user_model()
        cls.superuser = user_model.objects.create_superuser("config_admin", password="test-pass-123")
        cls.staff = user_model.objects.create_user("config_staff", is_staff=True, password="test-pass-123")
        cls.staff.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="monitoring", codename__in=("view_monitortask", "change_monitortask"),
        ))
        cls.hook = WebhookChannel.objects.create(name="Hook", alias="fixture-hook", url_env="IMPORT_ADMIN_HOOK")
        cls.route = reverse("admin:monitoring_monitortask_import_config")
        cls.list_route = reverse("admin:monitoring_monitortask_changelist")

    def test_admin_preview_confirms_and_downloads_json(self):
        self.client.force_login(self.superuser)
        self.assertContains(self.client.get(self.list_route), "导入任务配置")
        doc = config(channels=[self.hook.alias], detections={})
        file = SimpleUploadedFile("config.json", json.dumps(doc).encode("utf-8"), content_type="application/json")
        preview = self.client.post(self.route, {"stage": "preview", "configuration_file": file})
        self.assertContains(preview, "确认新增并暂停")
        self.assertFalse(MonitorTask.objects.exists())
        confirmed = self.client.post(self.route, {"stage": "confirm", "confirmation": preview.context["confirmation"]})
        self.assertRedirects(confirmed, self.list_route, fetch_redirect_response=False)
        self.assertTrue(any("全部处于暂停状态" in str(message) for message in get_messages(confirmed.wsgi_request)))
        task = MonitorTask.objects.get()
        self.assertFalse(task.enabled)
        self.assertEqual(list(task.channels.all()), [self.hook])
        export = self.client.post(self.list_route, {"action": "export_task_configs", "_selected_action": [task.pk]})
        self.assertEqual(export.status_code, 200)
        self.assertIn("attachment", export["Content-Disposition"])
        self.assertEqual(export.json()["tasks"][0]["config_id"], str(task.config_id))

    def test_confirm_rechecks_references_and_staff_direct_post_cannot_transfer(self):
        self.client.force_login(self.superuser)
        preview = self.client.post(self.route, {"stage": "preview", "document": json.dumps(config(channels=[self.hook.alias]))})
        confirmation = preview.context["confirmation"]
        self.assertFalse(MonitorTask.objects.exists())
        WebhookChannel.objects.filter(pk=self.hook.pk).update(alias="renamed")
        conflict = self.client.post(self.route, {"stage": "confirm", "confirmation": confirmation})
        self.assertContains(conflict, "通道别名不存在或不唯一")
        self.assertFalse(MonitorTask.objects.exists())

        self.client.force_login(self.staff)
        self.assertNotContains(self.client.get(self.list_route), "导入任务配置")
        self.assertEqual(self.client.post(self.route, {"stage": "confirm", "confirmation": confirmation}).status_code, 403)
        existing = MonitorTask.objects.create(name="Existing", owner="example", repo="pkg")
        export = self.client.post(self.list_route, {"action": "export_task_configs", "_selected_action": [existing.pk]})
        self.assertFalse(export.has_header("Content-Disposition"))
        self.assertEqual(MonitorTask.objects.count(), 1)

    def test_import_token_auth_requires_manual_value_and_never_copies_a_secret(self):
        self.client.force_login(self.superuser)
        doc = config("docker", target={"registry_target": "nginx", "registry_auth": "token", "registry_username": "demo"},
                     detections={"version": {"mode": "digest"}})
        preview = self.client.post(self.route, {"stage": "preview", "document": json.dumps(doc)})
        self.assertContains(preview, "启用前请打开此任务并填写访问令牌")
        self.assertFalse(MonitorTask.objects.exists())
        self.client.post(self.route, {"stage": "confirm", "confirmation": preview.context["confirmation"]})
        task = MonitorTask.objects.get()
        self.assertFalse(task.enabled)
        self.assertEqual(task.registry_auth, "token")
        self.assertEqual(task.registry_username, "demo")
        self.assertEqual(task.registry_token_encrypted, "")
        self.assertIsNone(task.detections.get().initialized_at)
        doc["tasks"][0]["target"]["registry_token"] = "fixture-no-plaintext-import"
        blocked = self.client.post(self.route, {"stage": "preview", "document": json.dumps(doc)})
        self.assertContains(blocked, "target 含当前来源不支持的字段")
        self.assertNotContains(blocked, "fixture-no-plaintext-import")
