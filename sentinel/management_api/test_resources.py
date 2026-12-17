import json
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from sentinel.monitoring.admin import MonitorTaskForm
from sentinel.monitoring.credentials import decrypt_secret, read_managed_credential
from sentinel.monitoring.models import (
    CredentialReference, Delivery, Detection, MonitorTask, ObservedObject, QueueRecord, UpdateEvent, WebhookChannel,
)
from sentinel.monitoring.task_config_io import apply_task_configs, export_task_configs
from sentinel.system_settings.models import ProxyServer

from .authentication import issue_key


@override_settings(CREDENTIAL_KEY=Fernet.generate_key().decode("ascii"))
class ManagementResourceAPITests(TestCase):
    root = "/api/v1/"

    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("management-resources")
        _, cls.token = issue_key(name="Resource key", user=cls.admin)

    def setUp(self):
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.token}")

    def test_channel_patch_preserves_webhook_secret_and_can_queue_disabled_channel(self):
        url = f"{self.root}channels/"
        created = self.client.post(url, {
            "name": "Lark", "alias": "lark", "kind": "lark",
            "webhook_url": "https://hooks.example.test/log/secret",
            "signing_secret": "retained secret",
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertNotIn("webhook_url", created.data)
        self.assertNotIn("signing_secret", created.data)
        channel = WebhookChannel.objects.get(pk=created.data["id"])
        destination, signing = channel.encrypted_webhook_url, channel.encrypted_signing_secret
        path = f"{url}{channel.pk}/"
        self.assertEqual(self.client.post(f"{path}default/").status_code, 200)
        changed = self.client.patch(path, {"name": "Renamed", "enabled": False}, format="json")
        self.assertEqual(changed.status_code, 200, changed.data)
        channel.refresh_from_db()
        self.assertEqual(channel.encrypted_webhook_url, destination)
        self.assertEqual(channel.encrypted_signing_secret, signing)
        self.assertFalse(channel.is_default)
        self.assertEqual(self.client.post(f"{path}default/").status_code, 409)
        queued = self.client.post(f"{path}test/")
        self.assertEqual(queued.status_code, 202, queued.data)
        delivery = Delivery.objects.get(pk=queued.data["delivery_id"])
        self.assertTrue(delivery.allow_disabled)
        queue = self.client.get(f"{self.root}queue-records/?batch_id={queued.data['batch_id']}")
        self.assertEqual(queue.data["count"], 1)
        self.assertEqual(self.client.delete(path).status_code, 409)

    def test_dingtalk_channel_creates_patches_and_uses_current_proxy_alias(self):
        collection = f"{self.root}channels/"
        proxy = ProxyServer.objects.create(name="Channel proxy", alias="channel-proxy", host="proxy.example.test", port=8080)
        config = {
            "name": "DingTalk", "alias": "ding-alerts", "kind": "dingtalk", "dingtalk_app_key": "sample-app",
            "dingtalk_app_secret": "sample-app-secret", "dingtalk_robot_code": "sample-robot",
            "dingtalk_open_conversation_id": "cid-sample", "proxy": proxy.alias,
        }
        for key, value in (("dingtalk_open_conversation_id", " "), ("dingtalk_card_template_id", "unsupported"),
                           ("dingtalk_app_secret", " "), ("proxy", "nonexistent"), ("bark_device_key", "inactive")):
            with self.subTest(field=key):
                invalid = self.client.post(collection, {**config, key: value}, format="json")
                self.assertEqual(invalid.status_code, 400, invalid.data)
                self.assertIn(key, invalid.data)
        created = self.client.post(collection, config, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["proxy"], proxy.alias)
        self.assertEqual(created.data["dingtalk_card_template_id"], "StandardCard")
        self.assertNotIn("dingtalk_app_secret", created.data)
        self.assertNotIn("bark_server_url", created.data)
        self.assertNotIn("chat_id", created.data)
        channel = WebhookChannel.objects.get(pk=created.data["id"])
        ciphertext = channel.encrypted_dingtalk_app_secret
        self.assertEqual(decrypt_secret(ciphertext), config["dingtalk_app_secret"])
        detail = f"{collection}{channel.pk}/"

        ProxyServer.objects.filter(pk=proxy.pk).update(enabled=False)
        updated = self.client.patch(detail, {"dingtalk_notes": "Existing disabled proxy is retained"}, format="json")
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(updated.data["proxy"], proxy.alias)
        protected = self.client.delete(f"{self.root}proxies/{proxy.pk}/")
        self.assertEqual(protected.status_code, 409, protected.data)
        self.assertIn("通知通道", protected.data["detail"])
        channel.refresh_from_db()
        self.assertEqual(channel.encrypted_dingtalk_app_secret, ciphertext)
        updated = self.client.patch(detail, {"dingtalk_app_secret": "new-app-secret"}, format="json")
        self.assertEqual(updated.status_code, 200, updated.data)
        channel.refresh_from_db()
        self.assertEqual(decrypt_secret(channel.encrypted_dingtalk_app_secret), "new-app-secret")
        self.assertFalse(Delivery.objects.filter(channel=channel).exists())

        switched = self.client.patch(detail, {
            "kind": "webhook", "webhook_url": "https://hooks.example.test/generic",
        }, format="json")
        self.assertEqual(switched.status_code, 200, switched.data)
        self.assertNotIn("proxy", switched.data)
        channel.refresh_from_db()
        self.assertIsNone(channel.proxy_id)

    def test_bark_channel_defaults_schema_and_explicit_test_enqueue(self):
        collection = f"{self.root}channels/"
        config = {"name": "Bark", "alias": "bark-alerts", "kind": "bark", "bark_device_key": "sample-device-key"}
        for key, value in (("bark_server_url", "ftp://example.test/"), ("bark_icon_url", "file:///tmp/icon"),
                           ("bark_device_key", "  "), ("bark_device_key", "invalid\x7fkey"), ("bark_level", "urgent")):
            with self.subTest(field=key):
                invalid = self.client.post(collection, {**config, key: value}, format="json")
                self.assertEqual(invalid.status_code, 400, invalid.data)
                self.assertIn(key, invalid.data)
        created = self.client.post(collection, config, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["bark_server_url"], "https://api.day.app")
        self.assertEqual(created.data["bark_group"], "Release Sentinel")
        self.assertEqual(created.data["bark_level"], "active")
        self.assertNotIn("bark_device_key", created.data)
        channel = WebhookChannel.objects.get(pk=created.data["id"])
        detail = f"{collection}{channel.pk}/"
        updated = self.client.patch(detail, {
            "bark_server_url": "http://bark.example.test/instance", "bark_level": "timeSensitive",
            "bark_group": "", "bark_sound": "alarm", "bark_icon_url": "https://icons.example.test/bark.png",
        }, format="json")
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(updated.data["bark_server_url"], "http://bark.example.test/instance")
        self.assertEqual(updated.data["bark_level"], "timeSensitive")
        self.assertEqual(updated.data["bark_group"], "")
        channel.refresh_from_db()
        self.assertEqual(decrypt_secret(channel.encrypted_bark_device_key), config["bark_device_key"])
        self.assertEqual(self.client.get(collection + "?kind=bark").data["count"], 1)
        self.assertFalse(Delivery.objects.filter(channel=channel).exists())

        queued = self.client.post(f"{detail}test/")
        self.assertEqual(queued.status_code, 202, queued.data)
        self.assertIsNone(Delivery.objects.get(pk=queued.data["delivery_id"]).event_id)
        self.assertFalse(UpdateEvent.objects.exists())

        schemas = self.client.get(self.root + "openapi.json").json()["components"]["schemas"]
        create = schemas["ChannelCreate"]
        self.assertIn("bark", create["properties"]["kind"]["enum"])
        self.assertIn("dingtalk", create["properties"]["kind"]["enum"])
        for secret in ("bark_device_key", "dingtalk_app_secret"):
            self.assertTrue(create["properties"][secret]["writeOnly"])
            self.assertNotIn(secret, schemas["ChannelRead"]["properties"])
        self.assertEqual(create["properties"]["bark_level"]["default"], "active")
        self.assertIn("upstream_request_id", schemas["Delivery"]["properties"])

    def test_task_configuration_uses_native_channel_aliases(self):
        bark = WebhookChannel.objects.create(name="Bark", alias="ios", kind="bark", is_default=True)
        ding = WebhookChannel.objects.create(name="DingTalk", alias="ding", kind="dingtalk")
        tasks = self.root + "tasks/"
        response = self.client.post(tasks, {
            "name": "Task with native channels", "source": "github", "target": {"owner": "org", "repo": "repo"},
            "detections": {"release": {}},
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["channels"], [bark.alias])
        task = MonitorTask.objects.get(pk=response.data["id"])

        patched = self.client.patch(f"{tasks}{task.pk}/", {"channels": [ding.alias]}, format="json")
        self.assertEqual(patched.status_code, 200, patched.data)
        self.assertEqual(patched.data["channels"], [ding.alias])
        updates = {"items": [{"config_id": str(task.config_id), "channels": [ding.alias, bark.alias]}]}
        preview = self.client.post(f"{tasks}bulk-upsert/", {**updates, "dry_run": True}, format="json")
        self.assertEqual(preview.data["items"][0]["result"], "updated")
        self.assertEqual(list(task.channels.all()), [ding])
        updated = self.client.post(f"{tasks}bulk-upsert/", updates, format="json")
        self.assertEqual(updated.data["items"][0]["result"], "updated")
        self.assertCountEqual(task.channels.all(), (ding, bark))

        exported = json.loads(export_task_configs(MonitorTask.objects.filter(pk=task.pk)))
        self.assertEqual(exported["tasks"][0]["channels"], [ding.alias, bark.alias])
        identity = uuid4()
        exported["tasks"][0]["config_id"] = str(identity)
        self.assertEqual(apply_task_configs(json.dumps(exported), MonitorTaskForm), 1)
        self.assertCountEqual(MonitorTask.objects.get(config_id=identity).channels.all(), (ding, bark))

    def test_credentials_keep_omitted_fields_and_hide_material_on_reads(self):
        path = f"{self.root}credentials/"
        response = self.client.post(path, {
            "name": "Account", "kind": "account", "username": "internal-name", "password": "secret-value",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertNotIn("password", response.data)
        self.assertNotIn("username", response.data)
        detail = f"{path}{response.data['id']}/"
        credential = CredentialReference.objects.get(pk=response.data["id"])
        initial_material = credential.encrypted_data
        self.assertEqual(self.client.patch(detail, {"description": "kept"}, format="json").status_code, 200)
        credential.refresh_from_db()
        self.assertEqual(credential.encrypted_data, initial_material)
        self.assertEqual(self.client.patch(detail, {"username": "new-name"}, format="json").status_code, 200)
        credential.refresh_from_db()
        self.assertEqual(read_managed_credential(credential), {"username": "new-name", "password": "secret-value"})
        self.assertEqual(self.client.patch(detail, {"env_name": "FORBIDDEN"}, format="json").status_code, 400)
        self.assertEqual(self.client.delete(detail).status_code, 204)

    def test_proxy_keeps_defaults_and_protects_references(self):
        path = f"{self.root}proxies/"
        response = self.client.post(path, {
            "name": "Proxy", "alias": "proxy", "host": "proxy.example.test", "port": 3128,
            "auth": "password", "username": "operator", "password": "hidden",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertNotIn("password", response.data)
        detail = f"{path}{response.data['id']}/"
        changed = self.client.patch(detail, {"notes": "kept"}, format="json")
        self.assertEqual(changed.status_code, 200, changed.data)
        proxy = ProxyServer.objects.get(pk=response.data["id"])
        self.assertEqual(decrypt_secret(proxy.encrypted_password), "hidden")
        with patch("sentinel.management_api.related_config.probe_proxy", return_value=11) as probe:
            self.assertEqual(self.client.post(f"{detail}test/").data["elapsed_ms"], 11)
            probe.assert_called_once_with(proxy)
        MonitorTask.objects.create(name="Task with proxy", owner="acme", repo="repo", proxy=proxy)
        self.assertEqual(self.client.delete(detail).status_code, 409)
        self.assertEqual(self.client.get(f"{path}?enabled=maybe").status_code, 400)

    def test_history_is_read_only_and_deleted_tasks_cannot_retry_or_reset(self):
        task = MonitorTask.objects.create(
            name="Historical task", owner="acme", repo="history", deleted_at=timezone.now(), enabled=False,
        )
        now = timezone.now()
        detection = Detection.objects.create(task=task, kind="tag")
        observation = ObservedObject.objects.create(
            detection=detection, generation=1, key="v1.0.0", value="sha", first_seen_at=now, last_seen_at=now,
        )
        event = UpdateEvent.objects.create(
            detection=detection, task_name=task.name, repository=task.repository, kind="tag", event_type="tag_created",
            new_value="v1.0.0", discovered_at=now,
        )
        channel = WebhookChannel.objects.create(name="Test channel")
        delivery = Delivery.objects.create(event=event, channel=channel, status="failed", payload={})
        for collection, pk in (
            ("events", event.pk), ("detections", detection.pk), ("observations", observation.pk),
            ("deliveries", delivery.pk),
        ):
            uri = f"{self.root}{collection}/"
            result = self.client.get(f"{uri}?task_id={task.pk}")
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data["results"][0]["id"], pk if isinstance(pk, int) else str(pk))
            self.assertEqual(result.data["results"][0]["config_id"], str(task.config_id))
            self.assertEqual(self.client.post(uri, {}, format="json").status_code, 405)
        self.assertEqual(self.client.get(f"{self.root}overview/").data["tasks"]["total"], 0)
        self.assertEqual(self.client.post(f"{self.root}deliveries/{delivery.pk}/retry/").status_code, 409)
        self.assertEqual(self.client.post(f"{self.root}detections/{detection.pk}/rebaseline/").status_code, 404)
        self.assertFalse(QueueRecord.objects.exists())

    def test_reset_live_detection_and_queue_failed_delivery(self):
        task = MonitorTask.objects.create(name="Active task", owner="acme", repo="active")
        now = timezone.now()
        detection = Detection.objects.create(task=task, kind="tag", initialized_at=now)
        event = UpdateEvent.objects.create(
            detection=detection, task_name=task.name, repository=task.repository, kind="tag",
            event_type="tag_created", new_value="v1.0.0", discovered_at=now,
        )
        delivery = Delivery.objects.create(
            event=event, channel=WebhookChannel.objects.create(name="Destination"), status="failed", payload={},
        )
        response = self.client.post(f"{self.root}deliveries/{delivery.pk}/retry/")
        self.assertEqual(response.status_code, 202, response.data)
        self.assertTrue(QueueRecord.objects.filter(batch_id=response.data["batch_id"], delivery=delivery).exists())
        reset = self.client.post(f"{self.root}detections/{detection.pk}/rebaseline/")
        self.assertEqual(reset.data["count"], 1)
        detection.refresh_from_db()
        self.assertIsNone(detection.initialized_at)
        self.assertEqual(detection.generation, 2)

    def test_views_require_the_existing_permission(self):
        user = get_user_model().objects.create_user("read-event-only")
        user.user_permissions.add(Permission.objects.get(codename="view_updateevent"))
        _, token = issue_key(name="Read only", user=user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(self.client.get(f"{self.root}events/").status_code, 200)
        for collection in ("deliveries", "proxies", "channels", "queue-records", "overview"):
            self.assertEqual(self.client.get(f"{self.root}{collection}/").status_code, 403)
        self.assertEqual(self.client.post(f"{self.root}channels/", {"name": "Unauthorized"}, format="json").status_code, 403)
