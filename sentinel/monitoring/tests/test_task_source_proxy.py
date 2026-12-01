from unittest.mock import patch

import httpx
from django.test import TestCase, override_settings

from sentinel.system_settings.models import ProxyServer

from ..checking import check_connection, check_task
from ..configuration import queue_connection_tests, save_task_configuration
from ..models import Detection, MonitorTask, ObservedObject, UpdateEvent
from ..sources import SourceClient


@override_settings(GITHUB_MIN_REQUEST_INTERVAL=0)
class TaskSourceProxyTests(TestCase):
    def setUp(self):
        self.proxy = ProxyServer.objects.create(name="Relay", alias="relay", host="127.0.0.1", port=8081)
        self.task = MonitorTask(
            name="Repository", owner="team", repo="project", proxy=self.proxy, notify_on_first_check=False,
        )
        self.rules = {Detection.Kind.COMMIT: {"branch": "main"}, Detection.Kind.TAG: {"include": "", "exclude": ""}}
        save_task_configuration(self.task, self.rules)

    def test_single_proxy_snapshot_covers_all_detections_and_pagination(self):
        requested = []
        ports = []
        real_client = httpx.Client

        def respond(request):
            requested.append(request.url.path)
            if len(requested) == 1:
                ProxyServer.objects.filter(pk=self.proxy.pk).update(port=8082)
            if request.url.path.endswith("/commits/heads/main"):
                return httpx.Response(200, json={"sha": "a", "commit": {}})
            if request.url.params.get("page") == "2":
                return httpx.Response(200, json=[{"name": "v2", "commit": {"sha": "b"}}])
            return httpx.Response(200, json=[{"name": "v1", "commit": {"sha": "a"}}], headers={
                "Link": '<https://api.github.com/repos/team/project/tags?per_page=100&page=2>; rel="next"',
            })

        def http_for_task(**options):
            self.assertFalse(options["trust_env"])
            ports.append(options["proxy"].url.port)
            return real_client(transport=httpx.MockTransport(respond), trust_env=False)

        collector = SourceClient()
        baselines = self.task.detections.order_by("pk").values_list("generation", "initialized_at", "last_value")
        with patch("sentinel.monitoring.sources.httpx.Client", side_effect=http_for_task):
            check_task(self.task.pk, collector)
            original_baselines = list(baselines.all())
            self.assertTrue(all(baseline[1] is not None for baseline in original_baselines))
            check_task(self.task.pk, collector)

        self.assertEqual(ports, [8081, 8082])
        self.assertEqual(requested, [
            "/repos/team/project/commits/heads/main", "/repos/team/project/tags", "/repos/team/project/tags",
        ] * 2)
        self.assertEqual(list(baselines.all()), original_baselines)
        self.assertEqual(ObservedObject.objects.count(), 3)
        self.assertFalse(UpdateEvent.objects.exists())

    def test_disabled_proxy_fails_formal_and_connection_checks_without_direct_client(self):
        ProxyServer.objects.filter(pk=self.proxy.pk).update(enabled=False)
        queue_connection_tests([self.task.pk])
        collector = SourceClient()
        with patch("sentinel.monitoring.sources.httpx.Client") as client:
            check_task(self.task.pk, collector)
            check_connection(self.task.pk, collector)
        client.assert_not_called()
        self.task.refresh_from_db()
        self.assertEqual(self.task.connection_status, MonitorTask.ConnectionStatus.FAILED)
        self.assertIn("代理已停用", self.task.connection_error)
        self.assertEqual(self.task.detections.filter(consecutive_failures=1, last_error__contains="代理已停用").count(), 2)
        self.assertFalse(ObservedObject.objects.exists())
