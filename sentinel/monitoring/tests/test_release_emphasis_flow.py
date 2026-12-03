import json

import httpx
from django.test import TestCase, override_settings
from django.utils import timezone

from ..checking import check_connection, check_task
from ..configuration import queue_connection_tests, save_task_configuration
from ..models import Delivery, Detection, MonitorTask, ReleaseSummary, RequestCache, UpdateEvent, WebhookChannel
from ..sources import SourceClient


@override_settings(GITHUB_MIN_REQUEST_INTERVAL=0)
class ReleaseEmphasisFlowTests(TestCase):
    def test_full_notes_survive_conditional_checks_and_only_labels_are_saved(self):
        task = MonitorTask(name="Node", owner="example", repo="node")
        settings = {"include_prereleases": False, "emphasis_enabled": True, "notify_release_notes": False}
        save_task_configuration(task, {Detection.Kind.RELEASE: settings})
        task.channels.add(WebhookChannel.objects.create(name="Notifications"))

        def release(number, body):
            return {
                "id": number, "tag_name": f"v{number}", "draft": False, "prerelease": False,
                "published_at": f"2026-01-0{number}T00:00:00Z", "body": body,
                "html_url": f"https://github.com/example/node/releases/tag/v{number}",
            }

        releases = [release(1, "Routine changes.\n" * 1400 + "\nThis is a MANDATORY UPGRADE for node operators.")]
        requests = []

        def github(request):
            path = request.url.path
            etag = f'"release-list-{len(releases)}"'
            validator = request.headers.get("If-None-Match")
            requests.append((path, validator))
            if path.endswith("/releases/latest"):
                return httpx.Response(200, json=releases[0])
            self.assertTrue(path.endswith("/releases"))
            if validator == etag:
                return httpx.Response(304)
            return httpx.Response(200, json=releases, headers={"ETag": etag})

        with httpx.Client(transport=httpx.MockTransport(github)) as http:
            source = SourceClient(http)
            queue_connection_tests([task.pk])
            check_connection(task.pk, source)
            self.assertFalse(UpdateEvent.objects.exists())
            check_task(task.pk, source)
            self.assertEqual(requests[1][1], '"release-list-1"')
            original = UpdateEvent.objects.get()
            self.assertEqual(original.event_type, UpdateEvent.Type.INITIAL_OBSERVATION)
            self.assertEqual(original.details["release_emphasis"], {"severity": "red", "labels": ["强制升级"]})
            self.assertNotIn("MANDATORY", original.details["release_notes"])
            delivery = Delivery.objects.get(event=original)
            self.assertEqual(delivery.payload["details"]["release_emphasis"], original.details["release_emphasis"])
            self.assertNotIn("release_notes", delivery.payload["details"])
            self.assertFalse(ReleaseSummary.objects.exists())
            self.assertNotIn("MANDATORY", json.dumps(list(RequestCache.objects.values_list("payload", flat=True))))

            before = task.detections.values_list("initialized_at", "generation").get()
            task.refresh_from_db()
            updated = {**settings, "emphasis_keywords": {"mandatory_upgrade": ["upgrade before checkpoint"]}}
            save_task_configuration(task, {Detection.Kind.RELEASE: updated})
            self.assertEqual(task.detections.values_list("initialized_at", "generation").get(), before)
            check_task(task.pk, source)
            self.assertIsNone(requests[-1][1])
            self.assertEqual(UpdateEvent.objects.count(), 1)

            published = release(2, "routine changes\n" * 50 + "\nUPGRADE BEFORE CHECKPOINT")
            published["published_at"] = timezone.now().isoformat()
            releases.insert(0, published)
            check_task(task.pk, source)
            check_task(task.pk, source)

        events = list(UpdateEvent.objects.order_by("discovered_at"))
        self.assertEqual([event.new_value for event in events], ["v1", "v2"])
        self.assertEqual(events[1].event_type, UpdateEvent.Type.RELEASE_PUBLISHED)
        self.assertEqual(events[1].details["release_emphasis"], {"severity": "red", "labels": ["强制升级"]})
        self.assertEqual(Delivery.objects.get(pk=delivery.pk).payload, delivery.payload)
