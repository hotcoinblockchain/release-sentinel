import json
import os
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from ..git_remote import GitRemoteClient
from ..models import Detection, MonitorTask
from ..proxies import ProxyConfig
from ..source_errors import SourceError


class GitProxyTests(SimpleTestCase):
    tag = Detection(kind=Detection.Kind.TAG)

    @patch.dict(os.environ, {
        "http_proxy": "http://wrong.example.test:9",
        "HTTPS_PROXY": "http://wrong.example.test:9",
        "ALL_PROXY": "socks5://wrong.example.test:9",
        "NO_PROXY": "example.test",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://example.test/.proxy",
        "GIT_CONFIG_VALUE_0": "http://wrong.example.test:9",
    })
    def test_git_isolates_proxy_and_selects_remote_dns_for_socks5(self):
        task = MonitorTask(git_remote_url="https://example.test/team/repo.git")
        proxy = ProxyConfig("socks5", "2001:db8::1", 1080, "proxy@user", "fixture:pass/#")
        for selected, expected in ((None, ""), (proxy, "socks5h://proxy%40user:fixture%3Apass%2F%23@[2001:db8::1]:1080")):
            with self.subTest(selected=selected is not None):
                client = GitRemoteClient(selected)
                with patch.object(client, "_run", return_value=(b"", b"", 0)) as run:
                    self.assertEqual(client.scan(task, self.tag), [])
                args, env, _ = run.call_args.args
                config = {
                    env[f"GIT_CONFIG_KEY_{index}"]: env[f"GIT_CONFIG_VALUE_{index}"]
                    for index in range(int(env["GIT_CONFIG_COUNT"]))
                }
                self.assertEqual(config["http.proxy"], expected)
                self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
                self.assertNotIn("http.https://example.test/.proxy", config)
                self.assertTrue({"http_proxy", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}.isdisjoint(env))
                self.assertNotIn("fixture", " ".join(args))

    @patch.dict(os.environ, {"SSH_AUTH_SOCK": "/tmp/fixture-ssh-agent"})
    def test_ssh_proxy_helper_uses_child_environment_and_preserves_agent(self):
        task = MonitorTask(git_remote_url="ssh://git@hostname.example.test:2222/team/repo.git", git_auth="ssh_agent")
        client = GitRemoteClient(ProxyConfig("https", "proxy.example.test", 4343, "proxy@user", "fixture:$"))

        def inspect(args, env, cwd):
            proxy = json.loads(env["RELEASE_SENTINEL_SSH_PROXY_CONFIG"])
            self.assertEqual((proxy["target_host"], proxy["target_port"]), ("hostname.example.test", 2222))
            self.assertEqual((proxy["host"], proxy["scheme"], proxy["port"]), ("proxy.example.test", "https", 4343))
            self.assertEqual(proxy["password"], "fixture:$")
            self.assertEqual(env["SSH_AUTH_SOCK"], "/tmp/fixture-ssh-agent")
            wrapper = Path(env["GIT_SSH"]).read_text()
            self.assertIn("ProxyCommand", wrapper)
            self.assertIn("StrictHostKeyChecking=yes", wrapper)
            self.assertNotIn("fixture:$", " ".join(args) + wrapper)
            self.assertNotIn("RELEASE_SENTINEL_SSH_PROXY_CONFIG", os.environ)
            self.assertTrue(Path(env["RELEASE_SENTINEL_SSH_PROXY_SCRIPT"]).is_file())
            return b"", b"", 0

        with patch.object(client, "_run", side_effect=inspect):
            self.assertEqual(client.scan(task, self.tag), [])

    def test_proxy_failures_are_sanitized(self):
        task = MonitorTask(git_remote_url="https://example.test/team/repo.git")
        client = GitRemoteClient(ProxyConfig("http", "proxy.example.test", 4343, "user", "fixture-secret"))
        for error, category in (
            (b"CONNECT tunnel failed, response 407; fixture-secret", "proxy"),
            (b"Unsupported proxy scheme; fixture-secret", "proxy"),
            (b"release-sentinel ssh proxy: connection timed out; fixture-secret", "timeout"),
        ):
            with (
                self.subTest(category=category),
                patch.object(client, "_run", return_value=(b"", error, 128)),
                self.assertRaises(SourceError) as raised,
            ):
                client.scan(task, self.tag)
            self.assertEqual(raised.exception.category, category)
            self.assertNotIn("fixture-secret", str(raised.exception))
