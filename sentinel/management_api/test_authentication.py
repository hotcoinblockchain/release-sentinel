from datetime import timedelta

from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase
from django.urls import resolve, reverse
from django.utils import timezone
from rest_framework.test import APIClient

from sentinel.monitoring.models import QueueRecord, ReleaseSummary

from .authentication import issue_key
from .models import APIKey


class APIKeyTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="agent")
        self.user.user_permissions.add(Permission.objects.get(codename="view_monitortask"))
        self.key, self.token = issue_key(name="Agent", user=self.user)
        self.client = APIClient()
        self.url = "/api/v1/tasks/"

    def authorize(self, token=None):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token or self.token}")

    def test_missing_malformed_and_revoked_keys_return_json_401(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["WWW-Authenticate"], "Bearer")
        self.assertEqual(response["Content-Type"], "application/json")
        self.authorize(self.token[:-1] + ("B" if self.token[-1] == "A" else "A"))
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.authorize()
        APIKey.objects.filter(pk=self.key.pk).update(enabled=False)
        self.assertEqual(self.client.get(self.url).status_code, 401)
        APIKey.objects.filter(pk=self.key.pk).update(enabled=True, expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.client.get(self.url).status_code, 401)
        APIKey.objects.filter(pk=self.key.pk).update(expires_at=None)
        get_user_model().objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self.client.get(self.url).status_code, 401)

    def test_each_key_uses_current_permissions_and_tracks_last_used(self):
        self.authorize()
        second, token = issue_key(name="Agent second", user=self.user)
        self.assertNotIn(self.token, self.key.token_hash)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.key.refresh_from_db()
        self.assertIsNotNone(self.key.last_used_at)
        self.authorize(token)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        second.refresh_from_db()
        self.assertIsNotNone(second.last_used_at)
        self.user.user_permissions.clear()
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_admin_displays_key_once_and_only_to_superuser(self):
        admin = get_user_model().objects.create_superuser(username="admin")
        self.client.force_login(admin)
        add = reverse("admin:management_api_apikey_add")
        response = self.client.post(add, {"name": "Integration", "user": self.user.pk, "enabled": "on", "_save": "1"})
        self.assertEqual(response.status_code, 200)
        token = response.context["token"]
        key = APIKey.objects.get(name="Integration")
        self.assertContains(response, token)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotContains(self.client.get(reverse("admin:management_api_apikey_change", args=[key.pk])), token)
        index = reverse("admin:management_api_apikey_changelist")
        self.assertContains(self.client.get(index), "/api/v1/openapi.json")
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(index).status_code, 403)

    def test_admin_deletion_requires_confirmation_and_csrf_and_revokes_only_the_selected_key(self):
        second, token = issue_key(name="Another key", user=self.user)
        self.authorize()
        self.assertEqual(self.client.get(self.url).status_code, 200)
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(get_user_model().objects.create_superuser(username="delete-admin"))
        change = reverse("admin:management_api_apikey_change", args=[self.key.pk])
        delete = reverse("admin:management_api_apikey_delete", args=[self.key.pk])
        index = reverse("admin:management_api_apikey_changelist")

        self.assertContains(browser.get(change), delete)
        confirmation = browser.get(delete)
        self.assertContains(confirmation, 'name="post" value="yes"')
        self.assertNotContains(confirmation, self.token)
        self.assertEqual(browser.post(delete, {"post": "yes"}).status_code, 403)
        self.assertTrue(APIKey.objects.filter(pk=self.key.pk).exists())

        csrf_data = {"post": "yes", "csrfmiddlewaretoken": browser.cookies["csrftoken"].value}
        self.assertRedirects(browser.post(delete, csrf_data), index)
        self.assertFalse(APIKey.objects.filter(pk=self.key.pk).exists())
        self.assertTrue(get_user_model().objects.filter(pk=self.user.pk).exists())
        self.assertTrue(APIKey.objects.filter(pk=second.pk).exists())
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.authorize(token)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_admin_batch_deletion_requires_superuser_and_confirmation(self):
        second, _ = issue_key(name="Another key", user=self.user)
        selected = [self.key.pk, second.pk]
        bulk = {"action": "delete_selected", ACTION_CHECKBOX_NAME: selected}
        delete = reverse("admin:management_api_apikey_delete", args=[self.key.pk])
        index = reverse("admin:management_api_apikey_changelist")

        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(delete).status_code, 403)
        self.assertEqual(self.client.post(delete, {"post": "yes"}).status_code, 403)
        self.assertEqual(self.client.post(index, {**bulk, "post": "yes"}).status_code, 403)
        self.assertEqual(APIKey.objects.filter(pk__in=selected).count(), 2)

        self.client.force_login(get_user_model().objects.create_superuser(username="batch-delete-admin"))
        self.assertContains(self.client.get(index), 'data-bulk-action="delete_selected"')
        confirmation = self.client.post(index, {**bulk, "index": "0"})
        self.assertContains(confirmation, 'name="post" value="yes"')
        self.assertEqual(APIKey.objects.filter(pk__in=selected).count(), 2)
        self.assertRedirects(self.client.post(index, {**bulk, "post": "yes"}), index)
        self.assertFalse(APIKey.objects.filter(pk__in=selected).exists())

    def test_openapi_has_bearer_auth_and_mutation_routes(self):
        response = self.client.get(reverse("management-api-openapi"))
        self.assertEqual(response.status_code, 200)
        schema = response.json()
        self.assertEqual(schema["components"]["securitySchemes"]["BearerAuth"]["scheme"], "bearer")
        self.assertIn("delete", schema["paths"]["/tasks/{id}/"])
        self.assertIn("post", schema["paths"]["/tasks/bulk-upsert/"])
        for path, methods in schema["paths"].items():
            identifier = "00000000-0000-4000-8000-000000000001" if path.startswith("/events/") else "1"
            view = resolve("/api/v1" + path.replace("{id}", identifier))
            for method in methods:
                self.assertTrue(callable(getattr(view.func.cls, method, None)), (path, method))

    def test_openapi_describes_precise_queries_and_queue_receipts(self):
        schema = self.client.get(reverse("management-api-openapi")).json()
        paths = schema["paths"]
        for resource, max_length in (("channels", 80), ("credentials", 80), ("proxies", 100)):
            params = {item["name"]: item["schema"] for item in paths[f"/{resource}/"]["get"]["parameters"]}
            self.assertEqual(params["id"]["minimum"], 1)
            self.assertEqual(params["alias"]["maxLength"], max_length)
        query_ids = next(item for item in paths["/tasks/"]["get"]["parameters"] if item["name"] == "ids")
        self.assertFalse(query_ids["explode"])
        self.assertEqual(query_ids["schema"]["items"]["type"], "integer")
        action = paths["/tasks/bulk-action/"]["post"]
        action_input = action["requestBody"]["content"]["application/json"]["schema"]
        self.assertEqual(action_input["properties"]["action"]["enum"], ["enable", "pause", "check", "test-connection"])
        self.assertTrue({"200", "202", "409"} <= action["responses"].keys())
        components = schema["components"]["schemas"]
        records = components["QueueRecord"]["properties"]
        self.assertEqual(records["status"]["enum"], QueueRecord.Status.values)
        self.assertEqual(records["kind"]["enum"], QueueRecord.Kind.values)
        self.assertTrue({"revision", "channel_id", "queued_at", "started_at", "finished_at"} <= records.keys())
        self.assertTrue({"queue_record_id", "queued_at", "revision"} <=
                        components["Queued"]["properties"]["items"]["items"]["properties"].keys())
        self.assertTrue({"batch_id", "queue_record_id", "delivery_id", "channel_id"} <=
                        set(components["DeliveryQueued"]["required"]))

    def test_openapi_describes_llm_test_responses_and_event_summary(self):
        schema = self.client.get(reverse("management-api-openapi")).json()
        tests = schema["paths"]["/llm-providers/{id}/test/"]["post"]["responses"]
        self.assertTrue({"200", "401", "502", "504"} <= tests.keys())
        components = schema["components"]["schemas"]
        self.assertTrue(components["LLMProviderCreate"]["properties"]["api_key"]["writeOnly"])
        self.assertNotIn("api_key", components["LLMProvider"]["properties"])
        for component in ("LLMProvider", "LLMProviderCreate", "LLMProviderPatch"):
            field = components[component]["properties"]["output_token_parameter"]
            self.assertEqual(field["enum"], ["max_tokens", "max_completion_tokens"])
            self.assertEqual(field["default"], "max_tokens")
        self.assertEqual(components["ReleaseSummary"]["properties"]["status"]["enum"],
                         ["not_generated", *ReleaseSummary.Status.values])
        self.assertEqual(components["Event"]["properties"]["release_summary"],
                         {"$ref": "#/components/schemas/ReleaseSummary"})

    def test_openapi_describes_both_model_discovery_requests(self):
        schema = self.client.get(reverse("management-api-openapi")).json()
        paths = schema["paths"]
        create = paths["/llm-providers/discover-models/"]["post"]
        saved = paths["/llm-providers/{id}/models/"]["post"]
        self.assertTrue(create["requestBody"]["required"])
        self.assertFalse(saved["requestBody"]["required"])
        for route in (create, saved):
            self.assertEqual(route["responses"]["200"]["content"]["application/json"]["schema"],
                             {"$ref": "#/components/schemas/LLMModelList"})
            self.assertTrue({"400", "401", "403", "502", "504"} <= route["responses"].keys())
        components = schema["components"]["schemas"]
        self.assertEqual(components["LLMDiscoverModels"]["required"], ["base_url"])
        self.assertEqual(set(components["LLMDiscoverOverrides"]["properties"]),
                         {"base_url", "proxy", "api_key", "timeout_seconds"})

    def test_ambiguous_or_invalid_json_is_rejected(self):
        self.user.user_permissions.add(Permission.objects.get(codename="add_monitortask"))
        self.authorize()
        for body in (rb'{"name":"a","name":"b"}', rb'{"name":"\ud800"}', rb'{"n":NaN}'):
            with self.subTest(body=body):
                response = self.client.post(self.url, body, content_type="application/json")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response["Content-Type"], "application/json")
