import uuid
from datetime import timedelta
from unittest.mock import patch

import httpx
from django.conf import settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from sentinel.monitoring.checking import check_task
from sentinel.monitoring.http_cache import cache_key
from sentinel.monitoring.models import Delivery, Detection, MonitorTask, ObservedObject, RequestCache, UpdateEvent, WebhookChannel
from sentinel.monitoring.web_source import HEADERS, Page, WebSourceClient
from sentinel.monitoring.web_versions import extract_versions


class PhaseThreeMigrationTests(TransactionTestCase):
    before = ("monitoring", "0003_web_version_sources")
    after = ("monitoring", "0013_release_summaries")

    def test_upgrade_preserves_web_state_and_old_webhook_outbox(self):
        self.addCleanup(lambda: MigrationExecutor(connection).migrate([self.after]))
        executor = MigrationExecutor(connection)
        executor.migrate([self.before])
        prior = executor.loader.project_state([self.before]).apps
        now = timezone.now()
        url = "https://release.example.org/current"
        old_args = {
            "name": "Website", "source": "web", "web_url": url, "connection_status": "ok", "connection_checked_at": now,
            "connection_preview": {"selected": [{"version": "1.3"}]}, "check_requested_at": now,
            "connection_requested_at": now, "schedule_revision": 2, "request_revision": 4, "connection_request_revision": 6,
        }
        task = prior.get_model("monitoring", "MonitorTask").objects.create(**old_args)
        second = prior.get_model("monitoring", "MonitorTask").objects.create(**old_args)
        rules = {"pattern": r"Version (?P<version>[0-9.]+)", "strategy": "single"}
        item = prior.get_model("monitoring", "Detection").objects.create(
            task_id=task.pk, kind="version", generation=3, revision=7, rules=rules, initialized_at=now,
            last_value={"version": "1.3", "final_url": url}, consecutive_failures=9, error_category="upstream",
        )
        observed = prior.get_model("monitoring", "ObservedObject").objects.create(
            detection_id=item.pk, generation=3, key="1.3", value="1.3", last_seen_at=now, first_seen_at=now,
        )
        event = prior.get_model("monitoring", "UpdateEvent").objects.create(
            id=uuid.uuid4(), detection_id=item.pk, kind="version", event_type="version_changed", source="web",
            task_name=task.name, repository=url, new_value="1.3", old_value="1.2", discovered_at=now,
        )
        legacy_payload = {"event_id": str(event.pk), "new_value": "1.3", "detection_type": "version"}
        channels, deliveries = [], []
        for status in ("sent", "pending", "retry"):
            channel = prior.get_model("monitoring", "WebhookChannel").objects.create(
                name="Same channel name", url_env="LEGACY_HOOK",
            )
            channels.append(channel.pk)
            task.channels.add(channel)
            deliveries.append(prior.get_model("monitoring", "Delivery").objects.create(
                event_id=event.pk, channel_id=channel.pk, payload=legacy_payload,
                status=status, next_attempt_at=now + timedelta(minutes=5),
            ))
        key = cache_key([
            "web-versions-v1", url, "web", sorted(rules.items()), sorted(HEADERS.items()),
            (settings.WEB_MAX_BYTES, settings.WEB_MAX_MATCHES, settings.WEB_MAX_CANDIDATES),
        ])
        cached = extract_versions("Version 1.3", url, "web", rules)
        cache = prior.get_model("monitoring", "RequestCache").objects.create(key=key, etag='"current"', payload=cached)

        MigrationExecutor(connection).migrate([self.after])
        current = MonitorTask.objects.get(pk=task.pk)
        self.assertNotEqual(current.config_id, MonitorTask.objects.get(pk=second.pk).config_id)
        for field, value in old_args.items():
            self.assertEqual(getattr(current, field), value)
        self.assertFalse(current.failure_alerts_enabled)
        self.assertEqual(list(current.channels.values_list("pk", flat=True)), channels)
        self.assertEqual(WebhookChannel.objects.filter(pk__in=channels).values("alias").distinct().count(), 3)
        self.assertEqual(WebhookChannel.objects.filter(pk__in=channels, kind="webhook", url_env="LEGACY_HOOK").count(), 3)
        migrated = Detection.objects.get(pk=item.pk)
        self.assertEqual((migrated.generation, migrated.revision, migrated.initialized_at), (3, 7, now))
        self.assertEqual(migrated.consecutive_failures, 9)
        self.assertEqual(migrated.alert_failure_count, 0)
        self.assertEqual(RequestCache.objects.get(pk=cache.pk).payload, cached)
        for old_delivery in deliveries:
            row = Delivery.objects.get(pk=old_delivery.pk)
            self.assertEqual((row.status, row.channel_id, row.event_id, row.payload, row.next_attempt_at),
                             (old_delivery.status, old_delivery.channel_id, event.pk, legacy_payload, old_delivery.next_attempt_at))

        with patch.object(WebSourceClient, "_request", return_value=Page(304, url, httpx.Headers())) as request:
            check_task(current.pk, WebSourceClient())
            self.assertEqual(request.call_args.args[2].get("If-None-Match"), '"current"')
        self.assertEqual(list(UpdateEvent.objects.values_list("pk", flat=True)), [event.pk])
        self.assertEqual(Delivery.objects.count(), 3)
        self.assertEqual(ObservedObject.objects.get().pk, observed.pk)
