from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from sentinel.monitoring.models import CredentialReference, Delivery, Detection, MonitorTask, UpdateEvent, WebhookChannel


class SourceAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("sources-admin")
        cls.api_token = CredentialReference.objects.create(name="API access", kind="token")
        cls.git_account = CredentialReference.objects.create(name="Git account", kind="account")
        cls.ssh_key = CredentialReference.objects.create(name="SSH key", kind="ssh_key")

    def setUp(self):
        self.client.force_login(self.admin)
        self.add_url = reverse("admin:monitoring_monitortask_add")
        self.list_url = reverse("admin:monitoring_monitortask_changelist")
        self.common_data = {"name": "Project", "enabled": "on", "interval_minutes": "15"}

    def test_github_add_uses_one_url_field_and_saves_repository_coordinates(self):
        page = self.client.get(self.add_url)
        self.assertContains(page, 'name="github_url"')
        self.assertNotContains(page, 'name="owner"')
        self.assertNotContains(page, 'name="repo"')
        self.assertNotIn("github_url", page.context["inactive_task_fields"])
        self.assertIn("gitlab_project", page.context["inactive_task_fields"])

        response = self.client.post(self.add_url, {
            **self.common_data, "source": "github", "checks": ["tag"],
            "github_url": "http://GitHub.com/OctoCat/package-name_v2.git/?tab=readme#readme",
        })
        self.assertRedirects(response, self.list_url)
        task = MonitorTask.objects.get()
        self.assertEqual((task.owner, task.repo), ("OctoCat", "package-name_v2"))

    def test_github_rejects_blank_or_unsafe_repository_urls_on_the_url_field(self):
        invalid_urls = (
            "", "https://gitlab.com/octocat/project", "https://github.com.example.org/octocat/project",
            "https://user@github.com/octocat/project", "https://github.com:443/octocat/project",
            "https://github.com/octocat/project/releases", "https://github.com/octo_cat/project",
            "https://github.com/octocat/..", "ssh://github.com/octocat/project",
        )
        for url in invalid_urls:
            with self.subTest(url=url):
                response = self.client.post(self.add_url, {
                    **self.common_data, "source": "github", "checks": ["tag"], "github_url": url,
                    "owner": "octocat", "repo": "project",
                })
                self.assertEqual(set(response.context["adminform"].form.errors), {"github_url"})
        self.assertFalse(MonitorTask.objects.exists())

    def test_gitlab_form_validates_source_and_persists_three_rules(self):
        data = {
            **self.common_data, "source": "gitlab", "checks": ["commit", "release", "tag"],
            "gitlab_api_url": "https://gitlab.example.org/forge/api/v4/", "gitlab_project": "team/sub/project",
            "token_credential": self.api_token.pk, "commit_branch": "maintenance/1.x",
            "release_include": "v1.*", "release_exclude": "*-rc*", "tag_exclude": "*-test",
            "github_url": "invalid" * 1000,
        }
        invalid = self.client.post(self.add_url, {**data, "gitlab_api_url": "file:///tmp/gitlab", "gitlab_project": "a//b"})
        self.assertEqual(set(invalid.context["adminform"].form.errors), {"gitlab_api_url", "gitlab_project"})
        self.assertFalse(MonitorTask.objects.exists())

        self.assertRedirects(self.client.post(self.add_url, data), self.list_url)
        task = MonitorTask.objects.get()
        self.assertEqual(task.source, MonitorTask.Source.GITLAB)
        self.assertEqual(task.gitlab_api_url, "https://gitlab.example.org/forge/api/v4")
        self.assertEqual(task.gitlab_project, "team/sub/project")
        self.assertEqual(task.token_credential, self.api_token)
        self.assertEqual((task.owner, task.repo), ("", ""))
        self.assertEqual(dict(task.detections.values_list("kind", "rules")), {
            "commit": {"branch": "maintenance/1.x"},
            "release": {"include": "v1.*", "exclude": "*-rc*"},
            "tag": {"include": "", "exclude": "*-test"},
        })
        edit_url = reverse("admin:monitoring_monitortask_change", args=[task.pk])
        form = self.client.get(edit_url).context["adminform"].form
        self.assertEqual(form["release_include"].value(), "v1.*")
        self.assertEqual(form["release_exclude"].value(), "*-rc*")

    def test_git_form_accepts_supported_transports_and_auth_modes(self):
        cases = (
            ("https://git.example.org/team/project.git", "anonymous", {}),
            ("https://git.example.org/team/project.git", "https_token", {
                "git_username_credential": self.git_account.pk,
            }),
            ("git@git.example.org:team/project.git", "ssh_agent", {}),
            ("ssh://git@git.example.org:2222/team/project.git", "ssh_key", {"ssh_key_credential": self.ssh_key.pk}),
        )
        for remote, auth, references in cases:
            with self.subTest(auth=auth):
                response = self.client.post(self.add_url, {
                    **self.common_data, **references, "name": auth, "source": "git", "git_auth": auth,
                    "git_remote_url": remote, "checks": ["commit", "tag"], "commit_branch": "main",
                })
                self.assertRedirects(response, self.list_url)
                task = MonitorTask.objects.get(name=auth)
                self.assertEqual(task.git_auth, auth)
                self.assertCountEqual(task.detections.values_list("kind", flat=True), ["commit", "tag"])
                for field, reference in references.items():
                    self.assertEqual(getattr(task, f"{field}_id"), reference)

    def test_edit_preserves_saved_fields_hidden_by_the_selected_source(self):
        task = MonitorTask.objects.create(
            name="Project", owner="octocat", repo="old", gitlab_project="group/project",
            git_username_env="LEGACY_GIT_USERNAME", token_env="LEGACY_TOKEN", web_url="https://example.org/releases",
        )
        baseline = timezone.now()
        detection = task.detections.create(
            kind=Detection.Kind.TAG, rules={"include": "", "exclude": ""}, initialized_at=baseline,
            last_value={"count": 1},
        )
        channel = WebhookChannel.objects.create(name="Receiver", url_env="TEST_NOTIFY_URL")
        change = reverse("admin:monitoring_monitortask_change", args=[task.pk])
        page = self.client.get(change)
        self.assertEqual(page.context["adminform"].form["github_url"].value(), "https://github.com/octocat/old")
        for field in ("token_env", "git_username_env", "ssh_key_env"):
            self.assertNotContains(page, f'name="{field}"')
        inline = page.context["inline_admin_formsets"][0].formset
        management = {field.html_name: field.value() for field in inline.management_form}
        data = {
            **management, **self.common_data, "source": "github", "checks": ["tag"], "channels": [channel.pk],
            "gitlab_project": "invalid" * 100,
        }
        self.assertRedirects(self.client.post(change, {
            **data, "github_url": "https://github.com/octocat/old.git/?tab=readme#readme",
        }), self.list_url)
        detection.refresh_from_db()
        self.assertEqual(detection.initialized_at, baseline)
        self.assertEqual(detection.last_value, {"count": 1})

        response = self.client.post(change, {
            **data, "github_url": "https://github.com/octocat/new", "token_credential": self.api_token.pk,
        })

        self.assertRedirects(response, self.list_url)
        task.refresh_from_db()
        self.assertEqual(task.repo, "new")
        self.assertEqual(task.gitlab_project, "group/project")
        self.assertEqual(task.git_username_env, "LEGACY_GIT_USERNAME")
        self.assertEqual(task.token_env, "")
        self.assertEqual(task.token_credential, self.api_token)
        self.assertEqual(task.web_url, "https://example.org/releases")
        self.assertEqual(list(task.channels.all()), [channel])
        detection.refresh_from_db()
        self.assertIsNone(detection.initialized_at)

    def test_git_form_rejects_release_and_invalid_or_incomplete_credentials(self):
        data = {
            **self.common_data, "source": "git", "checks": ["tag"],
            "git_remote_url": "https://git.example.org/team/project.git", "git_auth": "anonymous",
        }
        cases = (
            ({"checks": ["release"]}, {"checks"}),
            ({"git_remote_url": "file:///tmp/repo.git"}, {"git_remote_url"}),
            ({"git_auth": "https_token"}, {"git_username_credential", "token_credential"}),
            ({"git_auth": "ssh_agent"}, {"git_auth"}),
            ({"git_remote_url": "git@git.example.org:team/project.git", "git_auth": "ssh_key"}, {"ssh_key_credential"}),
        )
        for changes, fields in cases:
            with self.subTest(changes=changes):
                response = self.client.post(self.add_url, {**data, **changes})
                self.assertEqual(set(response.context["adminform"].form.errors), fields)
        self.assertFalse(MonitorTask.objects.exists())

    def test_connection_test_action_queues_independently_and_shows_result(self):
        task = MonitorTask.objects.create(
            name="Paused project", owner="octocat", repo="project", enabled=False,
        )
        detection = task.detections.create(kind=Detection.Kind.TAG, initialized_at=timezone.now())
        initialized_at = detection.initialized_at
        response = self.client.get(self.list_url)
        self.assertContains(response, task.get_connection_status_display())

        response = self.client.post(self.list_url, {
            "action": "request_connection_tests", ACTION_CHECKBOX_NAME: [task.pk],
        }, follow=True)
        self.assertContains(response, "1 个任务的连接测试已排队。")
        task.refresh_from_db()
        detection.refresh_from_db()
        self.assertIsNotNone(task.connection_requested_at)
        self.assertIsNone(task.check_requested_at)
        self.assertIsNone(task.connection_checked_at)
        self.assertEqual(detection.initialized_at, initialized_at)
        self.assertFalse(UpdateEvent.objects.exists())
        self.assertFalse(Delivery.objects.exists())

        edit_url = reverse("admin:monitoring_monitortask_change", args=[task.pk])
        for status, error in (
            (MonitorTask.ConnectionStatus.OK, ""),
            (MonitorTask.ConnectionStatus.FAILED, "authentication failed"),
        ):
            with self.subTest(status=status):
                MonitorTask.objects.filter(pk=task.pk).update(
                    connection_requested_at=None, connection_status=status,
                    connection_checked_at=timezone.now(), connection_error=error,
                )
                page = self.client.get(edit_url)
                self.assertContains(page, status.label)
                if error:
                    self.assertContains(page, error)
