import os
from unittest.mock import patch

import httpx
from django.core.exceptions import ValidationError
from django.db.models.deletion import ProtectedError
from django.test import TestCase, override_settings

from sentinel.monitoring.checking import check_task
from sentinel.monitoring.configuration import save_channel_configuration, save_credential_configuration, save_task_configuration
from sentinel.monitoring.delivery import retry_failed
from sentinel.monitoring.models import CredentialReference, Delivery, Detection, MonitorTask, RequestCache, UpdateEvent, WebhookChannel
from sentinel.monitoring.sources import SourceClient


class CredentialReferenceTests(TestCase):
    @override_settings(GITHUB_MIN_REQUEST_INTERVAL=0)
    def test_source_reference_changes_cache_without_resetting_baseline(self):
        task = MonitorTask(name="Project", owner="team", repo="project", notify_on_first_check=False)
        rules = {Detection.Kind.COMMIT: {"branch": "main"}}
        save_task_configuration(task, rules)
        requests = []

        def respond(request):
            if request.url.path == "/user":
                return httpx.Response(200, json={"id": 41})
            requests.append((request.headers.get("Authorization"), request.headers.get("If-None-Match")))
            if request.headers.get("If-None-Match"):
                return httpx.Response(304)
            return httpx.Response(200, json={"sha": "a" * 40}, headers={"ETag": '"same"'})

        credential = CredentialReference.objects.create(alias="source-token", kind="token", env_name="SOURCE_REFERENCE_1")
        with httpx.Client(transport=httpx.MockTransport(respond)) as http:
            collector = SourceClient(http)
            check_task(task.pk, collector)
            baseline = task.detections.get().initialized_at
            task.token_credential = credential
            save_task_configuration(task, rules)
            self.assertEqual(task.detections.get().initialized_at, baseline)
            with patch.dict(os.environ, {"SOURCE_REFERENCE_1": ""}):
                check_task(task.pk, collector)
            item = task.detections.get()
            self.assertEqual(item.error_category, "configuration")
            self.assertIn("SOURCE_REFERENCE_1", item.last_error)
            self.assertEqual(len(requests), 1)

            with patch.dict(os.environ, {"SOURCE_REFERENCE_1": "fixture-token"}):
                check_task(task.pk, collector)
                check_task(task.pk, collector)
            self.assertEqual(requests[1:], [("Bearer fixture-token", None), ("Bearer fixture-token", '"same"')])
        self.assertEqual(task.detections.get().initialized_at, baseline)
        self.assertEqual(RequestCache.objects.count(), 2)
        self.assertFalse(UpdateEvent.objects.exists())
        with self.assertRaises(ProtectedError):
            credential.delete()

    def test_target_edits_preserve_unfinished_deliveries_and_disallow_old_destination_resend(self):
        credential = CredentialReference.objects.create(alias="destination", kind="webhook", env_name="OLD_HOOK")
        channel = WebhookChannel.objects.create(name="Receiver", url_credential=credential)
        delivery = Delivery.objects.create(channel=channel, payload={"event_type": "test"})
        channel.kind = WebhookChannel.Kind.LARK
        with self.assertRaises(ValidationError):
            save_channel_configuration(channel)
        credential.env_name = "ANOTHER_HOOK"
        with self.assertRaises(ValidationError):
            save_credential_configuration(credential)
        self.assertEqual(CredentialReference.objects.get(pk=credential.pk).env_name, "OLD_HOOK")
        with self.assertRaises(ProtectedError):
            credential.delete()

        Delivery.objects.filter(pk=delivery.pk).update(status=Delivery.Status.FAILED)
        save_credential_configuration(credential)
        channel.refresh_from_db()
        self.assertEqual(channel.target_revision, 1)
        self.assertEqual(retry_failed([delivery.pk]), 0)
        self.assertEqual(Delivery.objects.get(pk=delivery.pk).status, Delivery.Status.FAILED)
