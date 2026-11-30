import json
from types import SimpleNamespace
from uuid import uuid4

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from sentinel.system_settings.backup_tasks import export_task_rows, restore_task_rows
from sentinel.system_settings.models import ProxyServer

from ..admin import MonitorTaskForm
from ..checking import check_task
from ..configuration import save_task_configuration
from ..models import Delivery, Detection, MonitorTask, ObservedObject, UpdateEvent, WebhookChannel
from ..task_config_io import TaskConfigError, apply_task_configs, export_task_configs, prepare_task_configs
from .test_task_config_io import config


class ProxyTaskConfigurationTests(TestCase):
    def setUp(self):
        self.proxy = ProxyServer.objects.create(
            name="Relay", alias="relay", host="fixture.local", port=3128, encrypted_password="test-encoded-password",
        )

    def test_import_preview_resolves_aliases_and_export_contains_no_proxy_credentials(self):
        alias = self.proxy.alias
        proxied = {**config(label="Proxied")["tasks"][0], "proxy": alias}
        direct = {**config(label="Direct")["tasks"][0], "proxy": None}
        legacy = config(label="Old direct")["tasks"][0]
        def raw(rows):
            return json.dumps({"format_version": 1, "tasks": rows})

        for invalid in ("missing", "", 123):
            with self.subTest(invalid=invalid), self.assertRaises(TaskConfigError):
                prepare_task_configs(raw([direct, {**proxied, "proxy": invalid}]), MonitorTaskForm)
        ProxyServer.objects.filter(pk=self.proxy.pk).update(enabled=False)
        with self.assertRaisesMessage(TaskConfigError, "代理已停用"):
            apply_task_configs(raw([direct, proxied]), MonitorTaskForm)
        self.assertFalse(MonitorTask.objects.exists())

        ProxyServer.objects.filter(pk=self.proxy.pk).update(enabled=True)
        self.assertEqual(apply_task_configs(raw([direct, proxied, legacy]), MonitorTaskForm), 3)
        self.assertFalse(MonitorTask.objects.filter(enabled=True).exists())
        self.assertFalse(Detection.objects.filter(initialized_at__isnull=False).exists())
        exported = export_task_configs(MonitorTask.objects.all())
        self.assertNotIn(b"test-encoded-password", exported)
        self.assertEqual(
            {row["name"]: row["proxy"] for row in json.loads(exported)["tasks"]},
            {"Proxied": alias, "Direct": None, "Old direct": None},
        )

        backup = export_task_rows()
        proxied_row = next(row for row in backup if row["name"] == "Proxied")
        legacy_row = next(row for row in backup if row["name"] == "Old direct")
        self.assertEqual(proxied_row["proxy"], alias)
        legacy_row.pop("proxy")
        self.assertEqual(restore_task_rows(backup, {}, {}), 0)
        self.assertEqual(restore_task_rows([{**proxied_row, "config_id": str(uuid4())}], {}, {}), 1)

    def test_switching_proxy_preserves_observations_baseline_and_outbox(self):
        task = MonitorTask(name="Monitor", source="web", web_url="https://fixture.invalid/")
        rules = {"version": {"pattern": r"v(?P<version>\d+)", "strategy": "all"}}
        save_task_configuration(task, rules)
        task.channels.add(WebhookChannel.objects.create(name="Sink", alias="sink"))
        item = task.detections.get()
        def result(version):
            return {
                "versions": [{"version": version, "raw_versions": [version], "links": []}],
                "strategy": "all",
                "final_url": task.web_url,
            }
        check_task(task.pk, SimpleNamespace(scan=lambda *_: result("1")))
        check_task(task.pk, SimpleNamespace(scan=lambda *_: result("2")))
        before = task.detections.values("generation", "initialized_at", "last_value").get()
        observed = list(ObservedObject.objects.filter(detection=item).values_list("pk", "value"))
        deliveries = list(Delivery.objects.values())
        self.assertTrue(deliveries)
        event_ids = list(UpdateEvent.objects.values_list("pk", flat=True))
        for proxy in (self.proxy, None):
            task.proxy = proxy
            save_task_configuration(task, rules)
            task.refresh_from_db()
            self.assertEqual(task.proxy, proxy)
            check_task(task.pk, SimpleNamespace(scan=lambda *_: result("2")))
            self.assertEqual(task.detections.values("generation", "initialized_at", "last_value").get(), before)
            self.assertEqual(list(ObservedObject.objects.filter(detection=item).values_list("pk", "value")), observed)
            self.assertEqual(list(Delivery.objects.values()), deliveries)
            self.assertEqual(list(UpdateEvent.objects.values_list("pk", flat=True)), event_ids)


class ProxyMigrationTests(TransactionTestCase):
    def test_upgrade_preserves_runtime_rows_and_leaves_existing_tasks_direct(self):
        before = [
            ("monitoring", "0008_direct_notification_configuration"),
            ("system_settings", "0002_configurationbackup"),
        ]
        executor = MigrationExecutor(connection)
        after = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(after))
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps

        def model(name):
            return apps.get_model("monitoring", name)

        now = timezone.now()
        task = model("MonitorTask").objects.create(name="Existing", owner="team", repo="repository", schedule_revision=7)
        channel = model("WebhookChannel").objects.create(name="Sink", alias="sink")
        task.channels.add(channel)
        item = model("Detection").objects.create(
            task=task, kind="tag", initialized_at=now, generation=4, rules={"include": "v*"},
        )
        model("ObservedObject").objects.create(
            detection=item, generation=4, key="v1", value="abc", first_seen_at=now, last_seen_at=now,
        )
        event = model("UpdateEvent").objects.create(
            detection=item, kind="tag", event_type="tag_created", new_value="abc", discovered_at=now,
        )
        model("Delivery").objects.create(event=event, channel=channel, status="retry", payload={})
        model("RequestCache").objects.create(key="old", etag="fixture")
        names = ("MonitorTask", "Detection", "ObservedObject", "UpdateEvent", "Delivery", "RequestCache")
        preserved = {name: model(name).objects.values().get() for name in names}

        upgrade = MigrationExecutor(connection)
        upgrade.migrate(after)
        apps = upgrade.loader.project_state(after).apps
        for name, row in preserved.items():
            self.assertEqual(model(name).objects.values(*row).get(), row)
        upgraded = model("MonitorTask").objects.get(pk=task.pk)
        self.assertIsNone(upgraded.proxy_id)
        self.assertEqual(list(upgraded.channels.values_list("pk", flat=True)), [channel.pk])
        self.assertFalse(ProxyServer.objects.exists())
