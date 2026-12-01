from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from sentinel.monitoring.models import CredentialReference, MonitorTask, QueueRecord, WebhookChannel
from sentinel.system_settings.models import ProxyServer


TASKS = "/api/v1/tasks/"


class ManagementQueryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("management-query-admin")
        cls.unprivileged = get_user_model().objects.create_user("management-query-unprivileged")
        cls.resource_pairs = {}
        for collection, model, fields in (
            ("channels", WebhookChannel, {}),
            ("credentials", CredentialReference, {"kind": "token", "env_name": "TEST_UPSTREAM_TOKEN"}),
            ("proxies", ProxyServer, {"host": "proxy.example.test", "port": 8080}),
        ):
            cls.resource_pairs[collection] = tuple(
                model.objects.create(name="shared-display", alias=alias, **fields)
                for alias in (f"{collection}-Exact", f"{collection}-backup")
            )

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def test_resource_identity_filters_are_exact_and_intersect_before_pagination(self):
        for collection, (first, second) in self.resource_pairs.items():
            path = f"/api/v1/{collection}/"
            for query, expected in (
                ({"id": second.pk}, [second.pk]),
                ({"alias": first.alias}, [first.pk]),
                ({"id": first.pk, "alias": first.alias}, [first.pk]),
                ({"id": first.pk, "alias": second.alias}, []),
                ({"alias": first.alias.lower()}, []),
                ({"alias": "shared-display"}, []),
                ({"id": 9999}, []),
            ):
                with self.subTest(collection=collection, query=query):
                    response = self.client.get(path, {**query, "page_size": 1})
                    self.assertEqual(response.status_code, 200, response.data)
                    self.assertEqual(response.data["count"], len(expected))
                    self.assertEqual([row["id"] for row in response.data["results"]], expected)
            self.assertEqual(self.client.get(path, {"name": "shared"}).data["count"], 2)
            self.assertEqual(self.client.get(f"{path}9999/").status_code, 404)

    def test_invalid_resource_identity_filters_return_field_errors(self):
        for collection in self.resource_pairs:
            for field, value in (
                ("id", ""), ("id", "0"), ("id", "1.0"), ("id", "9223372036854775808"),
                ("id", ["1", "2"]), ("alias", ""), ("alias", "invalid/alias"), ("alias", ["one", "two"]),
            ):
                with self.subTest(collection=collection, field=field, value=value):
                    response = self.client.get(f"/api/v1/{collection}/", {field: value})
                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertIn(field, response.data)

    def test_task_references_require_aliases_even_when_display_names_repeat(self):
        target = {"owner": "example", "repo": "package"}
        payload = {"name": "Referenced resources", "source": "github", "target": target, "detections": {"release": {}}}
        for overrides, error_field in (
            ({"channels": ["shared-display"]}, "channels.0"),
            ({"proxy": "shared-display"}, "proxy"),
            ({"target": {**target, "token_credential": "shared-display"}}, "target"),
        ):
            with self.subTest(field=error_field):
                response = self.client.post(TASKS, {**payload, **overrides}, format="json")
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn(error_field, response.data)
        channel, _ = self.resource_pairs["channels"]
        credential, _ = self.resource_pairs["credentials"]
        proxy, _ = self.resource_pairs["proxies"]
        response = self.client.post(TASKS, {
            **payload, "channels": [channel.alias], "proxy": proxy.alias,
            "target": {**target, "token_credential": credential.alias},
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["channels"], [channel.alias])
        self.assertEqual(response.data["proxy"], proxy.alias)
        self.assertEqual(response.data["target"]["token_credential"], credential.alias)

    def test_task_ids_filter_excludes_deleted_and_missing_and_paginates_in_stable_order(self):
        first = MonitorTask.objects.create(name="Same", owner="example", repo="first")
        second = MonitorTask.objects.create(name="Same", owner="example", repo="second")
        paused = MonitorTask.objects.create(name="Paused", owner="example", repo="paused", enabled=False)
        registry = MonitorTask.objects.create(name="Registry", source="pypi", registry_target="example")
        deleted = MonitorTask.objects.create(name="Deleted", enabled=False, deleted_at=timezone.now())
        unrequested = MonitorTask.objects.create(name="Unrequested", owner="example", repo="another")
        ids = f"{second.pk},{first.pk},{second.pk},{paused.pk},{registry.pk},{deleted.pk},{unrequested.pk + 1}"
        response = self.client.get(TASKS, {"ids": ids, "source": "github", "enabled": "true", "page_size": 1})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(set(response.data), {"count", "previous", "next", "results"})
        self.assertEqual(response.data["count"], 2)
        self.assertEqual([row["id"] for row in response.data["results"]], [first.pk])
        next_page = urlsplit(response.data["next"])
        response = self.client.get(f"{next_page.path}?{next_page.query}")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row["id"] for row in response.data["results"]], [second.pk])
        self.assertIsNone(response.data["next"])
        self.assertFalse(QueueRecord.objects.exists())

    @override_settings(API_BATCH_LIMIT=2)
    def test_invalid_and_over_limit_task_ids_return_field_errors_before_deduplication(self):
        task = MonitorTask.objects.create(name="Example", owner="example", repo="package")
        for ids in (
            "", "0", "-1", "+1", "01", "1.0", "１", "1, 2", "1,", "9223372036854775808", "1,1,1", ["1", "2"],
        ):
            with self.subTest(ids=ids):
                response = self.client.get(TASKS, {"ids": ids})
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn("ids", response.data)
        response = self.client.get(TASKS, {"ids": f"{task.pk},{task.pk}"})
        self.assertEqual(response.data["count"], 1)

    def test_identity_filters_preserve_view_permissions(self):
        self.client.force_authenticate(self.unprivileged)
        self.assertEqual(self.client.get(TASKS, {"ids": "1,2"}).status_code, 403)
        for collection, (resource, _) in self.resource_pairs.items():
            self.assertEqual(self.client.get(f"/api/v1/{collection}/", {"id": resource.pk}).status_code, 403)
