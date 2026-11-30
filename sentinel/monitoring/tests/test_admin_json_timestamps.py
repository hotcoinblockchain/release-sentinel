from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from ..models import Delivery, Detection, MonitorTask, UpdateEvent, WebhookChannel


@override_settings(SYSTEM_TIME_ZONE=ZoneInfo("Asia/Shanghai"))
class ReadOnlyJSONTimestampTests(TestCase):
    observed_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    utc_value = observed_at.isoformat()
    local_value = "2026-01-02T11:04:05+08:00"

    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("timezone-admin")
        task = MonitorTask.objects.create(name="Fixture", owner="example", repo="repo")
        cls.detection = task.detections.create(
            kind=Detection.Kind.COMMIT,
            last_value={"upstream_at": cls.utc_value, "message": cls.utc_value},
        )
        cls.event = UpdateEvent.objects.create(
            detection=cls.detection, task_name=task.name, repository=task.repository,
            kind=Detection.Kind.COMMIT, event_type=UpdateEvent.Type.SOURCE_FAILED,
            discovered_at=cls.observed_at, upstream_at=cls.observed_at,
            details={"first_failed_at": cls.utc_value, "error": "<legacy text>"},
        )
        cls.delivery = Delivery.objects.create(
            event=cls.event, channel=WebhookChannel.objects.create(name="Fixture"),
            payload=cls.event.webhook_payload(),
        )

    def setUp(self):
        self.client.force_login(self.admin)

    def page(self, obj):
        return self.client.get(reverse(f"admin:monitoring_{obj._meta.model_name}_change", args=(obj.pk,)))

    def test_known_json_timestamps_localize_without_changing_wire_payload(self):
        baseline = self.event.webhook_payload()
        detection = self.page(self.detection)
        self.assertContains(detection, f"&quot;upstream_at&quot;: &quot;{self.local_value}&quot;")
        self.assertNotContains(detection, f"&quot;upstream_at&quot;: &quot;{self.utc_value}&quot;")
        self.assertContains(detection, f"&quot;message&quot;: &quot;{self.utc_value}&quot;")

        event = self.page(self.event)
        self.assertContains(event, f"&quot;first_failed_at&quot;: &quot;{self.local_value}&quot;")
        self.assertNotContains(event, f"&quot;first_failed_at&quot;: &quot;{self.utc_value}&quot;")
        self.assertContains(event, "&lt;legacy text&gt;")

        delivery = self.page(self.delivery)
        for key in ("discovered_at", "upstream_at", "first_failed_at"):
            self.assertContains(delivery, f"&quot;{key}&quot;: &quot;{self.local_value}&quot;")
            self.assertNotContains(delivery, f"&quot;{key}&quot;: &quot;{self.utc_value}&quot;")

        self.detection.refresh_from_db()
        self.event.refresh_from_db()
        self.delivery.refresh_from_db()
        self.assertEqual(self.detection.last_value["upstream_at"], self.utc_value)
        self.assertEqual(self.event.webhook_payload(), baseline)
        self.assertEqual(self.delivery.payload, baseline)

    def test_malformed_timestamps_and_other_json_values_are_preserved(self):
        self.delivery.payload = {"discovered_at": "unknown", "upstream_at": None, "details": [self.utc_value]}
        self.delivery.save(update_fields=["payload"])
        delivery = self.page(self.delivery)
        self.assertContains(delivery, "&quot;discovered_at&quot;: &quot;unknown&quot;")
        self.assertContains(delivery, "&quot;upstream_at&quot;: null")
        self.assertContains(delivery, f"&quot;details&quot;: [&quot;{self.utc_value}&quot;]")

        version = self.detection.task.detections.create(kind=Detection.Kind.VERSION, last_value={"version": self.utc_value})
        self.assertContains(self.page(version), f"&quot;version&quot;: &quot;{self.utc_value}&quot;")
