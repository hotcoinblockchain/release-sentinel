import json
import os
from unittest.mock import patch

import httpx
from django.test import TestCase, override_settings
from django.utils import timezone

from ..checking import check_task
from ..configuration import save_task_configuration
from ..delivery import process_due
from ..models import Delivery, Detection, MonitorTask, ObservedObject, UpdateEvent, WebhookChannel
from ..sources import SourceClient


@override_settings(GITHUB_MIN_REQUEST_INTERVAL=0)
@patch.dict(os.environ, {"TEST_RELEASE_NOTES_LARK": "https://robot.example/hooks/releases"})
class ReleaseNotesFlowTests(TestCase):
    def check_and_deliver(self, task, host, path, baseline, published, expected_notes):
        channel = WebhookChannel.objects.create(
            name="Release monitor", kind=WebhookChannel.Kind.LARK, url_env="TEST_RELEASE_NOTES_LARK",
        )
        task.channels.add(channel)
        upstream_releases = [baseline]
        received = []

        def source(request):
            self.assertEqual((request.method, request.url.host, request.url.path), ("GET", host, path))
            return httpx.Response(200, json=upstream_releases)

        def robot(request):
            self.assertEqual((request.method, str(request.url)), ("POST", os.environ["TEST_RELEASE_NOTES_LARK"]))
            received.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"code": 0})

        with (
            httpx.Client(transport=httpx.MockTransport(source)) as source_http,
            httpx.Client(transport=httpx.MockTransport(robot)) as robot_http,
        ):
            collector = SourceClient(source_http)
            check_task(task.pk, collector)
            self.assertIsNotNone(task.detections.get().initialized_at)
            self.assertFalse(UpdateEvent.objects.exists())
            self.assertFalse(Delivery.objects.exists())
            self.assertEqual(process_due(robot_http, 10), 0)
            self.assertEqual(received, [])

            if task.source == MonitorTask.Source.GITHUB:
                published = {**published, "published_at": timezone.now().isoformat()}
            upstream_releases.insert(0, published)
            check_task(task.pk, collector)
            event = UpdateEvent.objects.get(event_type=UpdateEvent.Type.RELEASE_PUBLISHED)
            self.assertEqual(event.new_value, published["tag_name"])
            self.assertEqual(event.details["release_notes"], expected_notes)
            self.assertEqual(event.source, task.source)
            queued = Delivery.objects.get(event=event, channel=channel)
            self.assertEqual(queued.payload["details"]["release_notes"], expected_notes)
            self.assertEqual(queued.status, Delivery.Status.PENDING)

            check_task(task.pk, collector)
            self.assertEqual(UpdateEvent.objects.count(), 1)
            self.assertEqual(Delivery.objects.count(), 1)
            self.assertEqual(process_due(robot_http, 10), 1)
            queued.refresh_from_db()
            self.assertEqual(queued.status, Delivery.Status.SENT)

        self.assertEqual(len(received), 1)
        card = received[0]
        self.assertEqual(card["msg_type"], "interactive")
        plain_text = [
            element["text"]["content"] for element in card["card"]["elements"]
            if element.get("tag") == "div" and element.get("text", {}).get("tag") == "plain_text"
        ]
        self.assertIn("Release notes", plain_text)
        self.assertIn(expected_notes, plain_text)

    def test_github_body_keeps_a_bounded_unicode_preview_from_source_to_lark(self):
        task = MonitorTask(
            name="GitHub fixture", source=MonitorTask.Source.GITHUB, owner="team", repo="project",
            notify_on_first_check=False,
        )
        save_task_configuration(task, {Detection.Kind.RELEASE: {"include_prereleases": False}})
        release = {"draft": False, "prerelease": False, "published_at": "2025-01-02T03:04:05Z"}
        baseline = {**release, "id": 1, "tag_name": "v1.0.0", "body": "Older GitHub release"}
        normalized = "第一行🚀\n  第二行\n" + "更新🌱" * 100 + "\n此尾部不会显示"
        body = " \r\n" + normalized.replace("\n", "\r\n") + "\r\n "
        published = {
            **release, "id": 2, "tag_name": "v2.0.0", "body": body,
            "html_url": "https://github.com/team/project/releases/tag/v2.0.0",
        }
        self.check_and_deliver(
            task, "api.github.com", "/repos/team/project/releases", baseline, published, normalized[:256] + "…",
        )

    @patch.dict(os.environ, {
        "TEST_RELEASE_NOTES_WEBHOOK": "https://receiver.example/releases",
        "TEST_RELEASE_NOTES_TELEGRAM": "123:RELEASE_FIXTURE_TOKEN",
    })
    def test_github_title_and_notes_choices_independently_control_all_delivery_payloads(self):
        channels = (
            WebhookChannel.objects.create(name="Webhook", url_env="TEST_RELEASE_NOTES_WEBHOOK"),
            WebhookChannel.objects.create(
                name="Lark", kind=WebhookChannel.Kind.LARK, url_env="TEST_RELEASE_NOTES_LARK",
            ),
            WebhookChannel.objects.create(
                name="Telegram", kind=WebhookChannel.Kind.TELEGRAM, bot_token_env="TEST_RELEASE_NOTES_TELEGRAM",
                chat_id="-10012345",
            ),
        )
        title = "Fixture release title"
        notes = "第一行🚀\n第二行改进\n" + "说明" * 130
        excerpt = notes[:256] + "…"
        old = {"id": 1, "tag_name": "v1", "draft": False, "prerelease": False}
        new = {**old, "id": 2, "tag_name": "v2", "name": title, "body": notes}
        releases = []
        received = {}

        def source(request):
            self.assertEqual(request.url.path, "/repos/team/project/releases")
            return httpx.Response(200, json=releases)

        def receiver(request):
            received[request.url.host] = json.loads(request.content)
            return httpx.Response(200, json={"ok": True} if request.url.host == "api.telegram.org" else {"code": 0})

        with (
            httpx.Client(transport=httpx.MockTransport(source)) as pages,
            httpx.Client(transport=httpx.MockTransport(receiver)) as notifications,
        ):
            collector = SourceClient(pages)
            for show_title, show_notes in ((True, True), (True, False), (False, True), (False, False), (None, None)):
                with self.subTest(title=show_title, notes=show_notes):
                    task = MonitorTask(name="GitHub fixture", owner="team", repo="project", notify_on_first_check=False)
                    rules = {"include_prereleases": True}
                    if show_title is not None:
                        rules.update(notify_release_title=show_title, notify_release_notes=show_notes)
                    save_task_configuration(task, {Detection.Kind.RELEASE: rules})
                    task.channels.set(channels)
                    releases[:] = [old]
                    received.clear()
                    check_task(task.pk, collector)
                    self.assertFalse(UpdateEvent.objects.filter(detection__task=task).exists())

                    prerelease = show_title is False and show_notes is True
                    releases.append({**new, "prerelease": prerelease})
                    check_task(task.pk, collector)
                    event = UpdateEvent.objects.get(detection__task=task)
                    kind = UpdateEvent.Type.RELEASE_PRERELEASED if prerelease else UpdateEvent.Type.RELEASE_PUBLISHED
                    self.assertEqual(event.event_type, kind)
                    self.assertEqual(event.details["title"], title)
                    self.assertEqual(event.details["release_notes"], excerpt)
                    self.assertEqual(ObservedObject.objects.get(detection=event.detection, key="2").details["title"], title)
                    self.assertEqual(process_due(notifications, 10), 3)

                    expected = dict(event.details)
                    if show_title is False:
                        expected.pop("title")
                    if show_notes is False:
                        expected.pop("release_notes")
                    self.assertEqual(received["receiver.example"]["details"], expected)
                    for delivery in Delivery.objects.filter(event=event):
                        self.assertEqual(delivery.payload["details"], expected)
                    lark = received["robot.example"]
                    self.assertEqual(lark["msg_type"], "interactive")
                    card_text = [element["text"]["content"] for element in lark["card"]["elements"]]
                    telegram = received["api.telegram.org"]["text"]
                    self.assertEqual(title in json.dumps(lark), show_title is not False)
                    self.assertEqual(title in telegram, show_title is not False)
                    self.assertEqual(excerpt in card_text, show_notes is not False)
                    self.assertEqual(excerpt in telegram, show_notes is not False)

    def test_gitlab_description_preserves_release_notes_lines_through_delivery(self):
        task = MonitorTask(
            name="GitLab fixture", source=MonitorTask.Source.GITLAB,
            gitlab_api_url="https://gitlab.example/api/v4", gitlab_project="team/project", notify_on_first_check=False,
        )
        save_task_configuration(task, {Detection.Kind.RELEASE: {"include": "", "exclude": ""}})
        release = {"released_at": "2025-01-02T03:04:05Z"}
        baseline = {**release, "tag_name": "v1.0.0", "description": "Older GitLab release"}
        published = {
            **release, "tag_name": "v2.0.0", "description": " \r改进跨平台支持\r  修复解析。\r ",
            "_links": {"self": "https://gitlab.example/team/project/-/releases/v2.0.0"},
        }
        self.check_and_deliver(
            task, "gitlab.example", "/api/v4/projects/team/project/releases",
            baseline, published, "改进跨平台支持\n  修复解析。",
        )
