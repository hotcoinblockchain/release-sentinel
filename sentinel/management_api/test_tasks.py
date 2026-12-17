from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from sentinel.monitoring.configuration import save_task_configuration
from sentinel.monitoring.models import Delivery, Detection, MonitorTask, QueueRecord, UpdateEvent, WebhookChannel
from sentinel.system_settings.models import LLMProvider, ProxyServer


TASKS = "/api/v1/tasks/"


def github(**overrides):
    return {
        "config_id": str(uuid4()), "name": "Example", "source": "github",
        "target": {"owner": "example", "repo": "package"}, "detections": {"release": {}},
        **overrides,
    }


class TaskAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("api-admin")
        cls.default_channel = WebhookChannel.objects.create(name="Default", alias="default", is_default=True)

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def post(self, path, data, expected):
        response = self.client.post(path, data, format="json")
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def patch(self, pk, data, expected):
        response = self.client.patch(f"{TASKS}{pk}/", data, format="json")
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def test_glob_lists_in_api_and_schema(self):
        rules = {"include": ["v*"], "exclude": ["*-rc*", "*-beta*"]}
        created = self.post(TASKS, github(detections={"release": rules}), 201)
        self.assertEqual(created["detections"]["release"]["include"], "v*")
        self.assertEqual(created["detections"]["release"]["exclude"], rules["exclude"])
        for invalid in ([""], ["x\n*"], [True], ["x" * 256], ["v*"] * 21):
            data = {"detections": {"release": {"exclude": invalid}}}
            self.assertIn("detections.release.exclude", self.patch(created["id"], data, 400))
        schema = self.client.get("/api/v1/openapi.json").json()["components"]["schemas"]
        detections = schema["TaskCreate"]["properties"]["detections"]["properties"]
        choices = detections["release"]["properties"]["exclude"]["oneOf"]
        self.assertEqual([option["type"] for option in choices], ["string", "array"])
        self.assertEqual(choices[1]["maxItems"], 20)

    def test_single_crud_defaults_filters_and_validation(self):
        first = self.post(TASKS, github(), 201)
        pk = first["id"]
        self.assertFalse(first["enabled"])
        self.assertEqual(first["channels"], ["default"])
        self.assertEqual(first["runtime"]["status"], "paused")
        self.assertEqual(self.client.get(f"{TASKS}{pk}/").json()["config_id"], first["config_id"])
        self.post(TASKS, github(config_id=first["config_id"]), 409)
        self.post(TASKS, github(enabled=True, channels=[]), 201)
        row = self.patch(pk, {"target": {"repo": "replacement"}, "channels": []}, 200)
        self.assertEqual(row["target"], {"owner": "example", "repo": "replacement"})
        self.assertEqual(row["channels"], [])
        self.assertIn("target.misspelled", self.patch(pk, {"target": {"misspelled": "value"}}, 400))
        self.assertIn("runtime", self.patch(pk, {"runtime": {}}, 400))
        self.assertIn("config_id", self.patch(pk, {"config_id": str(uuid4())}, 400))
        self.assertEqual(self.client.get(TASKS, {"unknown": "field"}).status_code, 400)
        self.assertEqual(self.client.get(TASKS, {
            "name": "exam", "source": "github", "enabled": "false", "config_id": first["config_id"], "page_size": 1,
        }).json()["results"][0]["id"], pk)
        self.assertEqual(self.client.delete(f"{TASKS}{pk}/").status_code, 204)
        self.assertEqual(self.client.delete(f"{TASKS}{pk}/").status_code, 204)
        self.assertEqual(self.client.get(f"{TASKS}{pk}/").status_code, 404)
        self.assertIn("config_id", self.post(TASKS, github(config_id=first["config_id"]), 409))

    def test_release_summary_partial_updates_and_exact_filters(self):
        provider = LLMProvider.objects.create(name="Summary", alias="summary", base_url="https://llm.example.test/v1",
                                              model="test-model")
        task = self.post(TASKS, github(), 201)
        pk = task["id"]
        self.assertEqual(task["release_summary"], {"enabled": False, "provider": None})
        self.assertIn("release_summary.provider", self.patch(pk, {"release_summary": {"enabled": True}}, 400))
        self.assertIn("release_summary.provider", self.patch(pk, {"release_summary": {"provider": "missing"}}, 400))
        configured = self.patch(pk, {"release_summary": {"enabled": True, "provider": provider.alias}}, 200)
        self.assertEqual(configured["release_summary"], {"enabled": True, "provider": provider.alias})
        self.assertIn("release_summary.provider", self.patch(pk, {"release_summary": {"provider": None}}, 400))
        self.assertIn("release_summary.enabled", self.patch(pk, {"detections": {"tag": {}}}, 400))
        self.assertIn("release_summary.enabled", self.post(TASKS, github(
            source="gitlab", target={"gitlab_project": "group/project"}, detections={"tag": {}},
            release_summary={"enabled": True, "provider": provider.alias},
        ), 400))
        self.assertEqual(self.client.get(TASKS, {
            "release_summary_enabled": "true", "release_summary_provider": provider.alias,
        }).json()["results"][0]["id"], pk)
        self.assertEqual(self.client.get(TASKS, {"release_summary_provider": "summ"}).json()["count"], 0)
        for query in ({"release_summary_enabled": ""}, {"release_summary_provider": "not/an/alias"},
                      {"release_summary_provider": [provider.alias, provider.alias]}):
            self.assertEqual(self.client.get(TASKS, query).status_code, 400)

        provider.enabled = False
        provider.save(update_fields=["enabled"])
        renamed = self.patch(pk, {"name": "New name"}, 200)
        self.assertEqual(renamed["release_summary"], configured["release_summary"])
        disabled = self.patch(pk, {"release_summary": {"enabled": False}}, 200)
        self.assertEqual(disabled["release_summary"], {"enabled": False, "provider": provider.alias})
        self.assertIn("release_summary.provider", self.patch(pk, {"release_summary": {"enabled": True}}, 400))
        cleared = self.patch(pk, {"release_summary": {"provider": None}}, 200)
        self.assertEqual(cleared["release_summary"], {"enabled": False, "provider": None})

    def test_summary_bulk_preview_and_updates_preserve_schedule_and_baseline(self):
        proxy = ProxyServer.objects.create(name="Disabled", alias="disabled", host="proxy.example.test",
                                           port=3128, enabled=False)
        provider = LLMProvider.objects.create(name="Model", alias="model", base_url="https://llm.example.test/v1",
                                              model="model")
        blocked = LLMProvider.objects.create(name="Blocked", alias="blocked", base_url=provider.base_url,
                                             model=provider.model, proxy=proxy)
        payload = github(enabled=True)
        row = self.post(TASKS, payload, 201)
        task = MonitorTask.objects.get(pk=row["id"])
        detection = task.detections.get()
        detection.initialized_at = timezone.now()
        detection.last_value = {"count": 2}
        detection.save(update_fields=["initialized_at", "last_value"])
        before_rules = list(task.detections.values())
        task_runtime = (task.next_check_at, task.schedule_revision, task.request_revision)
        path = f"{TASKS}bulk-upsert/"
        changes = {"config_id": row["config_id"], "release_summary": {"enabled": True, "provider": provider.alias}}
        create = github(release_summary={"enabled": True, "provider": blocked.alias})
        preview = self.post(path, {"items": [changes, create], "dry_run": True}, 200)
        self.assertEqual(preview["summary"], {"created": 0, "updated": 1, "unchanged": 0, "failed": 1})
        self.assertIn("release_summary.provider", preview["items"][1]["errors"])
        self.assertFalse(MonitorTask.objects.get(pk=task.pk).release_summary_enabled)
        self.assertEqual(self.post(path, {"items": [changes]}, 200)["items"][0]["result"], "updated")
        self.assertEqual(self.post(path, {"items": [changes]}, 200)["items"][0]["result"], "unchanged")
        task.refresh_from_db()
        self.assertTrue(task.release_summary_enabled)
        self.assertEqual((task.next_check_at, task.schedule_revision, task.request_revision), task_runtime)
        self.assertEqual(list(task.detections.values()), before_rules)
        self.assertFalse(QueueRecord.objects.exists())
        self.assertFalse(UpdateEvent.objects.exists())
        self.assertFalse(Delivery.objects.exists())

    def test_first_check_notification_defaults_and_updates_without_changing_runtime(self):
        schema = self.client.get("/api/v1/openapi.json").json()["components"]["schemas"]
        self.assertIs(schema["TaskCreate"]["properties"]["notify_on_first_check"]["default"], True)
        self.assertNotIn("default", schema["TaskPatch"]["properties"]["notify_on_first_check"])
        self.assertIn("initial_observation", schema["Event"]["properties"]["event_type"]["enum"])
        created = self.post(TASKS, github(enabled=True), 201)
        self.assertIs(created["notify_on_first_check"], True)
        pk = created["id"]
        task = MonitorTask.objects.get(pk=pk)
        task.detections.update(initialized_at=timezone.now(), first_check_completed=True, last_value={"count": 2})
        before = list(task.detections.values())
        schedule = (task.next_check_at, task.schedule_revision, task.request_revision)
        path = f"{TASKS}bulk-upsert/"
        update = {"config_id": created["config_id"], "notify_on_first_check": False}
        self.assertIn("notify_on_first_check", self.patch(pk, {"notify_on_first_check": "false"}, 400))
        self.assertIn("first_check_completed", self.patch(pk, {"first_check_completed": False}, 400))
        preview = self.post(path, {"items": [update, github()], "dry_run": True}, 200)
        self.assertEqual(preview["summary"], {"created": 1, "updated": 1, "unchanged": 0, "failed": 0})
        self.assertEqual(MonitorTask.objects.count(), 1)
        self.assertTrue(MonitorTask.objects.get(pk=pk).notify_on_first_check)
        self.assertEqual(self.post(path, {"items": [update]}, 200)["items"][0]["result"], "updated")
        self.assertEqual(self.post(path, {"items": [{"config_id": created["config_id"]}]}, 200)["items"][0]["result"],
                         "unchanged")
        self.assertIs(self.patch(pk, {"name": "Renamed"}, 200)["notify_on_first_check"], False)
        self.assertIs(self.client.get(f"{TASKS}{pk}/").json()["notify_on_first_check"], False)
        self.assertIs(self.client.get(TASKS).json()["results"][0]["notify_on_first_check"], False)
        task.refresh_from_db()
        self.assertEqual((task.next_check_at, task.schedule_revision, task.request_revision), schedule)
        self.assertEqual(list(task.detections.values()), before)
        self.assertFalse(QueueRecord.objects.exists())
        self.assertFalse(UpdateEvent.objects.exists())
        self.assertFalse(Delivery.objects.exists())

    def test_github_release_filters_accept_globs_and_normalize_blank_rules(self):
        created = self.post(TASKS, github(), 201)
        task = MonitorTask.objects.get(pk=created["id"])
        item = task.detections.get()
        item.rules = {}  # Previously saved rules could omit optional defaults.
        item.initialized_at = timezone.now()
        item.save(update_fields=["rules", "initialized_at"])
        blank = self.patch(task.pk, {"detections": {"release": {"include": "", "exclude": ""}}}, 200)
        self.assertEqual(blank["result"], "unchanged")
        self.assertIsNotNone(task.detections.get().initialized_at)

        rules = {"include": "v1.*", "exclude": "*-rc*"}
        filtered = self.patch(task.pk, {"detections": {"release": rules}}, 200)
        self.assertEqual(filtered["result"], "updated")
        self.assertEqual({key: filtered["detections"]["release"][key] for key in rules}, rules)
        self.assertIsNone(task.detections.get().initialized_at)

    def test_github_release_scan_pages_validates_and_preserves_observations(self):
        created = self.post(TASKS, github(), 201)
        self.assertEqual(created["detections"]["release"]["scan_pages"], 3)
        task = MonitorTask.objects.get(pk=created["id"])
        detection = task.detections.get()
        baseline = timezone.now()
        detection.initialized_at = baseline
        detection.first_check_completed = True
        detection.save(update_fields=["initialized_at", "first_check_completed"])
        task.detections.update(rules={"include_prereleases": False})

        def rules(scan_pages):
            return {"detections": {"release": {"scan_pages": scan_pages}}}

        field = "detections.release.scan_pages"
        for invalid in (0, 11, 100, True, "3", 3.5, None):
            with self.subTest(invalid=invalid):
                self.assertIn(field, self.patch(task.pk, rules(invalid), 400))
        self.assertIn(field, self.post(TASKS, github(
            source="gitlab", target={"gitlab_project": "group/project"}, **rules(2),
        ), 400))

        self.assertEqual(self.patch(task.pk, rules(3), 200)["result"], "unchanged")
        updated = self.patch(task.pk, rules(2), 200)
        self.assertEqual(updated["result"], "updated")
        self.assertEqual(updated["detections"]["release"]["scan_pages"], 2)
        self.assertEqual(self.patch(task.pk, rules(2), 200)["result"], "unchanged")
        self.assertEqual(self.patch(task.pk, {"detections": {"release": {}}}, 200)["result"], "unchanged")
        renamed = self.patch(task.pk, {"name": "Renamed"}, 200)
        self.assertEqual(renamed["detections"]["release"]["scan_pages"], 2)
        detection.refresh_from_db()
        self.assertEqual(detection.rules["scan_pages"], 2)
        self.assertEqual((detection.generation, detection.initialized_at, detection.first_check_completed),
                         (1, baseline, True))
        explicit = self.post(TASKS, github(**rules(10)), 201)
        self.assertEqual(explicit["detections"]["release"]["scan_pages"], 10)

        schemas = self.client.get("/api/v1/openapi.json").json()["components"]["schemas"]
        for name in ("TaskCreate", "TaskPatch", "Task"):
            schema = schemas[name]["properties"]["detections"]["properties"]["release"]["properties"]["scan_pages"]
            self.assertEqual((schema["type"], schema["minimum"], schema["maximum"]), ("integer", 1, 10))
            self.assertEqual(schema.get("default"), 3 if name == "TaskCreate" else None)

    def test_github_release_legacy_scan_cap_can_be_read_and_edited(self):
        created = self.post(TASKS, github(), 201)
        pk = created["id"]
        task = MonitorTask.objects.get(pk=pk)
        task.detections.update(
            rules={"scan_pages": 100, "include": "v*"}, initialized_at=timezone.now(), first_check_completed=True,
        )
        self.assertEqual(self.client.get(f"{TASKS}{pk}/").json()["detections"]["release"]["scan_pages"], 10)
        self.assertEqual(self.patch(pk, {"detections": {"release": {"include": "v*"}}}, 200)["result"], "unchanged")
        renamed = self.patch(pk, {"name": "Renamed"}, 200)
        self.assertEqual(renamed["detections"]["release"]["scan_pages"], 10)
        self.assertEqual(renamed["detections"]["release"]["include"], "v*")
        detection = task.detections.get()
        self.assertEqual((detection.rules["scan_pages"], detection.generation), (10, 1))
        self.assertTrue(detection.first_check_completed)

    def test_release_emphasis_validates_keywords_and_keeps_runtime_on_update(self):
        row = self.post(TASKS, github(enabled=True), 201)
        task = MonitorTask.objects.get(pk=row["id"])
        task.detections.update(initialized_at=timezone.now(), first_check_completed=True, last_value={"count": 2})
        runtime = (task.next_check_at, task.schedule_revision, task.request_revision)
        prior_detection = task.detections.values().get()
        field = "detections.release.emphasis_keywords"
        for invalid in ([], {"typo": ["demo"]}, {"mandatory_upgrade": "bad"}, {"mandatory_upgrade": [""]}):
            with self.subTest(invalid=invalid):
                self.assertIn(field, self.patch(task.pk, {"detections": {"release": {"emphasis_keywords": invalid}}}, 400))
        self.assertIn("detections.tag.emphasis_enabled", self.post(TASKS, github(
            detections={"tag": {"emphasis_enabled": True}},
        ), 400))

        rules = {"emphasis_enabled": True, "emphasis_keywords": {
            "mandatory_upgrade": [" custom   upgrade ", "CUSTOM UPGRADE"], "breaking_change": [],
        }}
        changes = {"config_id": row["config_id"], "detections": {"release": rules}}
        path = TASKS + "bulk-upsert/"
        self.assertEqual(self.post(path, {"items": [changes]}, 200)["items"][0]["result"], "updated")
        self.assertEqual(self.post(path, {"items": [changes]}, 200)["items"][0]["result"], "unchanged")
        task.refresh_from_db()
        record = task.detections.values().get()
        overrides = {"mandatory_upgrade": ["custom upgrade"], "breaking_change": []}
        self.assertEqual(record["rules"]["emphasis_keywords"], overrides)
        self.assertIs(record["rules"]["emphasis_enabled"], True)
        self.assertEqual({k: v for k, v in record.items() if k not in {"rules", "updated_at"}},
                         {k: v for k, v in prior_detection.items() if k not in {"rules", "updated_at"}})
        self.assertEqual((task.next_check_at, task.schedule_revision, task.request_revision), runtime)
        self.assertFalse(QueueRecord.objects.exists())

        disabled = self.patch(task.pk, {"detections": {"release": {"emphasis_enabled": False}}}, 200)
        self.assertIs(disabled["detections"]["release"].get("emphasis_enabled", False), False)
        self.assertEqual(disabled["detections"]["release"]["emphasis_keywords"], overrides)
        self.patch(task.pk, {"detections": {"release": {"emphasis_enabled": True}}}, 200)
        reset = self.patch(task.pk, {"detections": {"release": {"emphasis_keywords": {}}}}, 200)
        self.assertIs(reset["detections"]["release"]["emphasis_enabled"], True)
        self.assertFalse(reset["detections"]["release"].get("emphasis_keywords"))

        schema = self.client.get("/api/v1/openapi.json").json()["components"]["schemas"]["TaskCreate"]
        emphasis = schema["properties"]["detections"]["properties"]["release"]["properties"]
        self.assertEqual(emphasis["emphasis_enabled"]["type"], "boolean")
        self.assertEqual(emphasis["emphasis_keywords"]["properties"]["mandatory_upgrade"]["items"]["type"], "string")

    def test_gitlab_release_options_are_editable_without_replacing_the_baseline(self):
        provider = LLMProvider.objects.create(name="Summary", alias="summary", base_url="https://llm.example.test/v1",
                                              model="test-model")
        row = self.post(TASKS, github(source="gitlab", target={"gitlab_project": "group/project"}), 201)
        task = MonitorTask.objects.get(pk=row["id"])
        baseline = timezone.now()
        task.detections.update(initialized_at=baseline, first_check_completed=True, last_value={"count": 2})
        schedule = task.schedule_revision, task.next_check_at
        release = {"emphasis_enabled": True, "emphasis_keywords": {"breaking_change": ["wire format"]}}
        summary = {"enabled": True, "provider": provider.alias}
        changes = {"config_id": row["config_id"], "detections": {"release": release}, "release_summary": summary}
        path = TASKS + "bulk-upsert/"
        self.assertEqual(self.post(path, {"items": [changes]}, 200)["items"][0]["result"], "updated")
        self.assertEqual(self.post(path, {"items": [changes]}, 200)["items"][0]["result"], "unchanged")
        saved = self.client.get(f"{TASKS}{task.pk}/").json()
        self.assertEqual({key: saved["detections"]["release"][key] for key in release}, release)
        self.assertEqual(saved["release_summary"], summary)
        task.refresh_from_db()
        item = task.detections.get()
        self.assertEqual((item.initialized_at, item.last_value), (baseline, {"count": 2}))
        self.assertEqual((task.schedule_revision, task.next_check_at), schedule)

    def test_batch_prep_failure_isolation_dry_run_and_normalized_no_op(self):
        good = github(enabled=True, channels=[], target={"owner": "fixture", "repo": "sample"})
        bad = github(detections={"commit": {"branch": ""}})
        duplicate = self.post(TASKS + "bulk-upsert/", {"items": [good, good]}, 400)
        self.assertIn("items.1.config_id", duplicate)
        self.assertFalse(MonitorTask.objects.exists())
        with override_settings(API_BATCH_LIMIT=1):
            self.post(TASKS + "bulk-upsert/", {"items": [good, bad]}, 400)
        self.assertFalse(MonitorTask.objects.exists())
        preview = self.post(TASKS + "bulk-upsert/", {"items": [good, bad], "dry_run": True}, 200)
        self.assertEqual(preview["summary"], {"created": 1, "updated": 0, "unchanged": 0, "failed": 1})
        self.assertIsNone(preview["items"][0]["id"])
        self.assertIn("detections.commit.branch", preview["items"][1]["errors"])
        self.assertFalse(MonitorTask.objects.exists())
        self.assertFalse(QueueRecord.objects.exists())

        applied = self.post(TASKS + "bulk-upsert/", {"items": [good, bad]}, 200)
        self.assertEqual(applied["summary"], preview["summary"])
        task = MonitorTask.objects.get()
        self.assertEqual(applied["items"][0]["id"], task.pk)
        self.assertEqual(list(task.channels.all()), [])
        detection = task.detections.get()
        detection.rules = {}  # Legacy representation omitted default flags.
        detection.initialized_at = timezone.now()
        detection.last_value = {"version": "original"}
        detection.save()
        before = list(task.detections.values())
        before_task = list(MonitorTask.objects.values())
        repeated = self.post(TASKS + "bulk-upsert/", {"items": [good]}, 200)
        self.assertEqual(repeated["items"][0]["result"], "unchanged")
        self.assertEqual(list(MonitorTask.objects.values()), before_task)
        self.assertEqual(list(task.detections.values()), before)
        self.assertFalse(UpdateEvent.objects.exists())
        self.assertFalse(Delivery.objects.exists())
        edited = self.post(TASKS + "bulk-upsert/", {"items": [{"config_id": good["config_id"], "name": "New name"}]}, 200)
        self.assertEqual(edited["items"][0]["result"], "updated")
        task.refresh_from_db()
        self.assertTrue(task.enabled)
        self.assertEqual(task.repo, "sample")
        self.assertEqual(list(task.channels.all()), [])
        self.assertEqual(list(task.detections.values()), before)

    def test_bulk_item_rolls_back_config_rules_and_channels_after_conflict(self):
        def save_then_fail(task, rules):
            save_task_configuration(task, rules)
            if task.name == "Conflict":
                task.channels.set([self.default_channel])
                raise IntegrityError("simulated conflict")

        batch = [github(name="Conflict"), github(name="Saved")]
        with patch("sentinel.management_api.tasks.save_task_configuration", side_effect=save_then_fail):
            result = self.post(TASKS + "bulk-upsert/", {"items": batch}, 200)
        self.assertEqual(result["items"][0]["status_code"], 409)
        saved = MonitorTask.objects.get()
        self.assertEqual(saved.name, "Saved")
        self.assertEqual(Detection.objects.get().task_id, saved.pk)
        self.assertEqual(list(self.default_channel.monitortask_set.all()), [saved])

    def test_all_source_payloads_and_registry_token_write_only(self):
        examples = (
            ("github", {"owner": "Example", "repo": "Name"}, {"release": {}}),
            ("gitlab", {"gitlab_project": "group/project"}, {"release": {}}),
            ("git", {"git_remote_url": "https://git.example.test/team/repo.git"}, {"tag": {}}),
            ("web", {"web_url": "https://site.example.test/versions"}, {"version": {"pattern": r"(?P<version>\d+\.\d+)"}}),
            ("directory", {"web_url": "https://site.example.test/downloads/"}, {"version": {"pattern": r"(?P<version>\d+\.\d+)"}}),
            ("docker", {"registry_target": "nginx"}, {"version": {}}),
            ("pypi", {"registry_target": "Sample_Package"}, {"version": {}}),
            ("npm", {"registry_target": "pkg", "registry_auth": "token", "registry_token": "write-only"}, {"version": {}}),
            ("maven", {"maven_group": "com.example", "registry_target": "package"}, {"version": {}}),
        )
        with override_settings(CREDENTIAL_KEY="aCwnbPT9KLgDWkcj84uTnTkt-Qqwi2OlTStBL40OZKI="):
            for source, target, detections in examples:
                with self.subTest(source=source):
                    payload = github(source=source, target=target, detections=detections)
                    created = self.post(TASKS, payload, 201)
                    self.assertNotIn("registry_token", created["target"])
                    self.assertEqual(
                        self.post(TASKS + "bulk-upsert/", {"items": [payload]}, 200)["items"][0]["result"], "unchanged",
                    )
                    if source == "npm":
                        task = MonitorTask.objects.get(pk=created["id"])
                        ciphertext = task.registry_token_encrypted
                        self.assertTrue(ciphertext)
                        self.patch(task.pk, {"name": "Renamed"}, 200)
                        task.refresh_from_db()
                        self.assertEqual(task.registry_token_encrypted, ciphertext)

    def test_operation_permissions_actions_and_bulk_delete(self):
        editor = get_user_model().objects.create_user("editor")
        editor.user_permissions.add(Permission.objects.get(codename="change_monitortask"))
        task = self.post(TASKS, github(), 201)
        pk = task["id"]
        self.client.force_authenticate(editor)
        self.assertEqual(self.client.get(f"{TASKS}{pk}/").status_code, 403)
        self.patch(pk, {"name": "Editor rename"}, 200)
        self.patch(pk, {"enabled": True}, 403)
        self.post(f"{TASKS}{pk}/enable/", {}, 403)
        self.assertEqual(self.client.delete(f"{TASKS}{pk}/").status_code, 403)

        self.client.force_authenticate(self.admin)
        self.post(f"{TASKS}{pk}/check/", {}, 409)
        pending = self.post(f"{TASKS}{pk}/test-connection/", {}, 202)
        self.assertTrue(QueueRecord.objects.filter(batch_id=pending["batch_id"], task_id=pk).exists())
        self.post(TASKS + "bulk-action/", {"ids": [pk], "action": "enable"}, 200)
        self.post(TASKS + "bulk-action/", {"ids": [pk], "action": "check"}, 202)
        delete = self.post(TASKS + "bulk-delete/", {"ids": [pk, 9999]}, 200)
        self.assertEqual(delete["summary"], {"deleted": 1, "unchanged": 0, "failed": 1})
        self.assertEqual(self.post(TASKS + "bulk-delete/", {"ids": [pk]}, 200)["items"][0]["result"], "unchanged")
        self.assertEqual(self.post(
            TASKS + "bulk-upsert/", {"items": [{"config_id": task["config_id"]}]}, 200,
        )["items"][0]["status_code"], 409)
        self.post(f"{TASKS}{pk}/test-connection/", {}, 404)
        self.assertEqual(self.client.get(TASKS).json()["count"], 0)
        self.assertFalse(QueueRecord.objects.filter(task_id=pk).exclude(status=QueueRecord.Status.CANCELED).exists())

    def test_existing_disabled_proxy_and_channel_are_preserved_on_partial_update(self):
        proxy = ProxyServer.objects.create(
            name="Proxy", alias="fixture", host="proxy.example.test", port=8080,
        )
        row = self.post(TASKS, github(proxy=proxy.alias), 201)
        ProxyServer.objects.filter(pk=proxy.pk).update(enabled=False)
        WebhookChannel.objects.filter(pk=self.default_channel.pk).update(is_default=False, enabled=False)
        patched = self.patch(row["id"], {"name": "Renamed", "proxy": proxy.alias}, 200)
        self.assertEqual(patched["proxy"], proxy.alias)
        self.assertEqual(patched["channels"], ["default"])
        self.patch(row["id"], {"proxy": None, "channels": []}, 200)
        new = github(channels=["default"])
        self.assertIn("channels", self.post(TASKS, new, 400))

    def test_legacy_environment_references_survive_update_and_are_not_writable(self):
        task = MonitorTask.objects.create(
            name="Legacy", source="github", owner="fixture", repo="package",
            token_env="PREVIOUS_GITHUB_TOKEN", enabled=False,
        )
        Detection.objects.create(task=task, kind=Detection.Kind.RELEASE)
        patched = self.patch(task.pk, {"name": "Renamed"}, 200)
        self.assertNotIn("token_env", patched["target"])
        task.refresh_from_db()
        self.assertEqual(task.token_env, "PREVIOUS_GITHUB_TOKEN")
        self.assertIn("target.token_env", self.patch(task.pk, {"target": {"token_env": "NEW_REF"}}, 400))
        self.patch(task.pk, {"target": {"token_credential": ""}}, 200)
        task.refresh_from_db()
        self.assertEqual(task.token_env, "")
