import os
import shutil
import signal
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import MagicMock, Mock, patch

from django.test import SimpleTestCase, override_settings

from ..git_remote import GitRemoteClient, normalize_git_remote
from ..models import Detection, MonitorTask
from ..source_errors import SourceError


OID_A = "a" * 40
OID_B = "b" * 40
OID_C = "c" * 40


def refs(*records):
    return "".join(f"{oid}\t{ref}\n" for oid, ref in records).encode("utf-8")


class GitRemoteTests(SimpleTestCase):
    def setUp(self):
        self.task = MonitorTask(
            name="Git project", source=MonitorTask.Source.GIT, git_remote_url="https://git.example.org/Team/Project.git",
            git_auth="anonymous",
        )
        self.branch = Detection(kind=Detection.Kind.COMMIT, rules={"branch": "release/1.x"})
        self.tags = Detection(kind=Detection.Kind.TAG)
        self.client = GitRemoteClient()

    def assert_category(self, category, detection):
        with self.assertRaises(SourceError) as error:
            self.client.scan(self.task, detection)
        self.assertEqual(error.exception.category, category)
        return str(error.exception)

    def test_validates_addresses_and_rejects_release(self):
        self.assertEqual(
            normalize_git_remote("HTTPS://GIT.Example.org:443/Team/Project.git"),
            "https://git.example.org/Team/Project.git",
        )
        self.assertEqual(
            normalize_git_remote("ssh://git@Git.Example.org:2222/Team/Project.git"),
            "ssh://git@git.example.org:2222/Team/Project.git",
        )
        self.assertEqual(normalize_git_remote("git@Git.Example.org:Team/Project.git"), "git@git.example.org:Team/Project.git")
        for address in (
            "/tmp/repository.git", "ext::helper", "http://git.example.org/a.git", "https://user:token@git.example.org/a.git",
            "git@git.example.org:repo;command", "ssh://git@git.example.org/%00.git", "https://git.example.org/a.git?secret=x",
        ):
            with self.subTest(address=address), self.assertRaises(ValueError):
                normalize_git_remote(address)
        with patch.object(self.client, "_run") as run:
            self.assert_category("configuration", Detection(kind=Detection.Kind.RELEASE))
            run.assert_not_called()

    def test_exact_branch_empty_tags_and_incomplete_output(self):
        suffix_match = "refs/heads/extra/refs/heads/release/1.x"
        exact = "refs/heads/release/1.x"
        with patch.object(
            self.client, "_run", return_value=(refs((OID_B, suffix_match), (OID_A, exact)), b"", 0)
        ) as run:
            self.assertEqual(
                self.client.scan(self.task, self.branch),
                {"sha": OID_A, "message": "", "url": "", "upstream_at": None},
            )
            args, env, _ = run.call_args.args
            self.assertEqual(args[-3:], ["--", self.task.git_remote_url, exact])
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")

        with patch.object(self.client, "_run", return_value=(refs((OID_B, suffix_match)), b"", 0)):
            self.assert_category("branch_missing", self.branch)
        with patch.object(self.client, "_run", return_value=(b"", b"", 2)):
            self.assert_category("branch_missing", self.branch)
            self.assert_category("command", self.tags)
        with patch.object(self.client, "_run", return_value=(b"", b"", 0)):
            self.assertEqual(self.client.scan(self.task, self.tags), [])

        for bad in (
            refs((OID_A, "refs/tags/missing^{}")), refs((OID_A, "refs/tags/wrong"), (OID_B, "refs/tags/wrong")),
            refs((OID_A, "refs/tags/truncated")).rstrip(), refs(("broken", "refs/tags/wrong")),
        ):
            with self.subTest(output=bad), patch.object(self.client, "_run", return_value=(bad, b"", 0)):
                self.assert_category("parse", self.tags)

    def test_sha256_tags_and_noncommit_targets(self):
        raw, target, light = "f" * 64, "b" * 64, "c" * 64
        payload = refs((target, "refs/tags/object/two^{}"), (light, "refs/tags/one"), (raw, "refs/tags/object/two"))
        with patch.object(self.client, "_run", return_value=(payload, b"", 0)):
            self.assertCountEqual(self.client.scan(self.task, self.tags), [
                {"name": "one", "sha": light, "raw_oid": light},
                {"name": "object/two", "sha": target, "raw_oid": raw},
            ])

    @skipUnless(shutil.which("git"), "System Git is required")
    def test_https_credentials_are_scoped_to_child_and_remote_host(self):
        self.task.git_auth = "https_token"
        self.task.git_username_env = "TEST_RS_GIT_USER"
        self.task.token_env = "TEST_RS_GIT_TOKEN"
        username, token = "automation", "fixture-only-token"

        def capture(args, env, cwd):
            self.assertNotIn(username, " ".join(args))
            self.assertNotIn(token, " ".join(args))
            self.assertNotIn(self.task.token_env, env)
            self.assertNotIn("GIT_TRACE", env)
            self.assertFalse(any(token in str(value) for key, value in env.items() if key.startswith("GIT_CONFIG")))
            self.assertEqual(Path(env["RELEASE_SENTINEL_GIT_HELPER"]).parent, Path(cwd))
            for host, expected in (("git.example.org", 0), ("unrelated.example.org", 128)):
                reply = subprocess.run(
                    ["git", "credential", "fill"], env=env, cwd=cwd,
                    input=f"protocol=https\nhost={host}\n\n", text=True,
                    capture_output=True, timeout=5,
                )
                self.assertEqual(reply.returncode, expected)
                if expected == 0:
                    self.assertIn(f"username={username}\n", reply.stdout)
                    self.assertIn(f"password={token}\n", reply.stdout)
                else:
                    self.assertNotIn(token, reply.stdout + reply.stderr)
            return b"", b"", 0

        with patch.dict(os.environ, {self.task.git_username_env: username}, clear=True):
            self.assert_category("configuration", self.tags)
        with (
            patch.dict(os.environ, {self.task.git_username_env: username, self.task.token_env: token, "GIT_TRACE": "1"}),
            patch.object(self.client, "_run", side_effect=capture),
        ):
            self.assertEqual(self.client.scan(self.task, self.tags), [])

    def test_ssh_agent_and_key_run_noninteractive_with_strict_host_checks(self):
        self.task.git_remote_url = "ssh://git@git.example.org:2222/team/project.git"
        self.task.git_auth = "ssh_agent"
        with patch.dict(os.environ, {}, clear=True):
            self.assert_category("configuration", self.tags)

        with TemporaryDirectory() as directory:
            key = Path(directory, "test key")
            key.touch(mode=0o600)
            ssh = Path(directory, "ssh")
            ssh.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
            ssh.chmod(0o700)

            def capture(args, env, cwd):
                self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "ssh")
                self.assertEqual(env["GIT_SSH_VARIANT"], "ssh")
                self.assertEqual(env["SSH_ASKPASS_REQUIRE"], "never")
                self.assertNotIn("GIT_SSH_COMMAND", env)
                result = subprocess.run(
                    [env["GIT_SSH"], "-p", "2222", "git@git.example.org", "git-upload-pack /repo"],
                    env=env, cwd=cwd, capture_output=True, text=True, timeout=5, check=True,
                )
                ssh_args = result.stdout.splitlines()
                self.assertIn("-oBatchMode=yes", ssh_args)
                self.assertIn("-oStrictHostKeyChecking=yes", ssh_args)
                self.assertEqual(ssh_args[-4:], ["-p", "2222", "git@git.example.org", "git-upload-pack /repo"])
                if self.task.git_auth == "ssh_agent":
                    self.assertEqual(env["SSH_AUTH_SOCK"], "/tmp/example-agent.sock")
                    self.assertIn("-oIdentityFile=none", ssh_args)
                    self.assertNotIn(str(key), ssh_args)
                else:
                    self.assertNotIn("SSH_AUTH_SOCK", env)
                    self.assertIn("-oIdentitiesOnly=yes", ssh_args)
                    self.assertEqual(ssh_args[ssh_args.index("-i") + 1], str(key.resolve()))
                return b"", b"", 0

            with (
                patch.dict(os.environ, {
                    "PATH": f"{directory}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
                    "SSH_AUTH_SOCK": "/tmp/example-agent.sock",
                    "TEST_RS_SSH_KEY": str(key),
                    "GIT_SSH_COMMAND": "unrelated",
                }),
                patch.object(self.client, "_run", side_effect=capture),
            ):
                self.assertEqual(self.client.scan(self.task, self.tags), [])
                self.task.git_auth = "ssh_key"
                self.task.ssh_key_env = "TEST_RS_SSH_KEY"
                self.assertEqual(self.client.scan(self.task, self.tags), [])
                key.unlink()
                self.assert_category("configuration", self.tags)

    def test_process_error_categories_and_timeout_cleanup(self):
        for stderr, category in (
            (b"fatal: Authentication failed example-token", "authorization"),
            (b"ssh: Connection refused", "network"),
            (b"Host key verification failed.", "host_key"),
            (b"fatal: other error example-token", "command"),
        ):
            with self.subTest(stderr=stderr), patch.object(
                self.client, "_run", return_value=(b"", stderr, 128)
            ):
                self.assertNotIn("example-token", self.assert_category(category, self.tags))
        with patch("sentinel.monitoring.git_remote.subprocess.Popen", side_effect=FileNotFoundError):
            self.assert_category("git_unavailable", self.tags)

        process = MagicMock()
        process.pid = 642
        process.communicate = Mock(side_effect=[subprocess.TimeoutExpired(["git"], 1), (b"", b"")])
        with (
            override_settings(GIT_TIMEOUT=1),
            patch("sentinel.monitoring.git_remote.subprocess.Popen", return_value=process) as open_process,
            patch("sentinel.monitoring.git_remote.os.killpg") as kill,
        ):
            self.assert_category("timeout", self.tags)
            self.assertTrue(open_process.call_args.kwargs["start_new_session"])
            kill.assert_called_once_with(process.pid, signal.SIGKILL)
            self.assertEqual(process.communicate.call_args_list[0].kwargs, {"timeout": 1})

    @skipUnless(shutil.which("git"), "System Git is required")
    def test_real_ls_remote_on_temporary_bare_repository(self):
        with TemporaryDirectory() as directory:
            remote = Path(directory, "repository.git")
            env = {
                **os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            }

            def git(*args, input=None):
                return subprocess.run(
                    ["git", *args], cwd=directory, env=env, input=input,
                    check=True, capture_output=True, text=True, timeout=5,
                ).stdout.strip()

            git("init", "--bare", str(remote))
            tree = git(f"--git-dir={remote}", "mktree", input="")
            first = git(f"--git-dir={remote}", "commit-tree", tree, "-m", "First")
            second = git(f"--git-dir={remote}", "commit-tree", tree, "-p", first, "-m", "Second")
            execute = self.client._run

            def local_only(args, child_env, cwd):
                index = args.index("--") + 1
                return execute(
                    [*args[:index], str(remote), *args[index + 1:]],
                    {**child_env, "GIT_ALLOW_PROTOCOL": "file"}, cwd,
                )

            with patch.object(self.client, "_run", side_effect=local_only):
                self.assertEqual(self.client.scan(self.task, self.tags), [])
                self.assert_category("branch_missing", self.branch)
                git(f"--git-dir={remote}", "update-ref", "refs/heads/release/1.x", first)
                git(f"--git-dir={remote}", "tag", "light", second)
                git(f"--git-dir={remote}", "tag", "-a", "annotated", first, "-m", "Tag one")
                self.assertEqual(self.client.scan(self.task, self.branch)["sha"], first)
                first_tags = {tag["name"]: tag for tag in self.client.scan(self.task, self.tags)}
                self.assertEqual(first_tags["light"]["raw_oid"], second)
                self.assertEqual(first_tags["annotated"]["sha"], first)
                self.assertNotEqual(first_tags["annotated"]["raw_oid"], first)

                git(f"--git-dir={remote}", "update-ref", "refs/heads/release/1.x", second)
                git(f"--git-dir={remote}", "tag", "-f", "-a", "annotated", first, "-m", "Recreated")
                self.assertEqual(self.client.scan(self.task, self.branch)["sha"], second)
                recreated = {tag["name"]: tag for tag in self.client.scan(self.task, self.tags)}
                self.assertEqual(recreated["annotated"]["sha"], first)
                self.assertNotEqual(recreated["annotated"]["raw_oid"], first_tags["annotated"]["raw_oid"])
                git(f"--git-dir={remote}", "tag", "-f", "-a", "annotated", second, "-m", "Retargeted")
                latest = {tag["name"]: tag for tag in self.client.scan(self.task, self.tags)}
                self.assertEqual(latest["annotated"]["sha"], second)
