from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from sentinel.monitoring.models import Delivery, Detection, MonitorTask, UpdateEvent


class SourceAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("sources-admin")

    def setUp(self):
        self.client.force_login(self.admin)
        self.add_url = reverse("admin:monitoring_monitortask_add")
        self.list_url = reverse("admin:monitoring_monitortask_changelist")
        self.common_data = {"name": "Project", "enabled": "on", "interval_minutes": "15"}

    def test_gitlab_form_validates_source_and_persists_three_rules(self):
        data = {
            **self.common_data, "source": "gitlab", "checks": ["commit", "release", "tag"],
            "gitlab_api_url": "https://gitlab.example.org/forge/api/v4/", "gitlab_project": "team/sub/project",
            "token_env": "MONITOR_GITLAB_TOKEN", "commit_branch": "maintenance/1.x",
            "release_include": "v1.*", "release_exclude": "*-rc*", "tag_exclude": "*-test",
        }
        invalid = self.client.post(self.add_url, {**data, "gitlab_api_url": "file:///tmp/gitlab", "gitlab_project": "a//b"})
        self.assertEqual(set(invalid.context["adminform"].form.errors), {"gitlab_api_url", "gitlab_project"})
        self.assertFalse(MonitorTask.objects.exists())

        self.assertRedirects(self.client.post(self.add_url, data), self.list_url)
        task = MonitorTask.objects.get()
        self.assertEqual(task.source, MonitorTask.Source.GITLAB)
        self.assertEqual(task.gitlab_api_url, "https://gitlab.example.org/forge/api/v4")
        self.assertEqual(task.gitlab_project, "team/sub/project")
        self.assertEqual(task.token_env, "MONITOR_GITLAB_TOKEN")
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
                "git_username_env": "MONITOR_GIT_USERNAME", "token_env": "MONITOR_GIT_TOKEN",
            }),
            ("git@git.example.org:team/project.git", "ssh_agent", {}),
            ("ssh://git@git.example.org:2222/team/project.git", "ssh_key", {"ssh_key_env": "MONITOR_SSH_KEY"}),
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
                    self.assertEqual(getattr(task, field), reference)

    def test_git_form_rejects_release_and_invalid_or_incomplete_credentials(self):
        data = {
            **self.common_data, "source": "git", "checks": ["tag"],
            "git_remote_url": "https://git.example.org/team/project.git", "git_auth": "anonymous",
        }
        cases = (
            ({"checks": ["release"]}, {"checks"}),
            ({"git_remote_url": "file:///tmp/repo.git"}, {"git_remote_url"}),
            ({"git_auth": "https_token"}, {"git_username_env", "token_env"}),
            ({"git_auth": "ssh_agent"}, {"git_auth"}),
            ({"git_remote_url": "git@git.example.org:team/project.git", "git_auth": "ssh_key"}, {"ssh_key_env"}),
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
