from pathlib import Path
from stat import S_IMODE
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from django.test import TestCase, override_settings

from ..credentials import encrypt_managed_credential
from ..git_remote import GitRemoteClient
from ..github import GitHubClient
from ..gitlab import GitLabClient
from ..models import CredentialReference, Detection, MonitorTask
from ..source_errors import SourceError


@override_settings(CREDENTIAL_KEY=Fernet.generate_key(), GITHUB_MIN_REQUEST_INTERVAL=0)
class ManagedSourceCredentialTests(TestCase):
    def credential(self, alias, kind, **values):
        return CredentialReference.objects.create(
            alias=alias, kind=kind, encrypted_data=encrypt_managed_credential(values),
        )

    def test_github_and_gitlab_isolate_cache_by_managed_reference_and_token_rotation(self):
        tag = Detection(kind=Detection.Kind.TAG)
        for collector, task, header, prefix in (
            (GitHubClient, MonitorTask(owner="org", repo="repo"), "Authorization", "Bearer "),
            (
                GitLabClient,
                MonitorTask(
                    source=MonitorTask.Source.GITLAB, gitlab_api_url="https://code.example.test/",
                    gitlab_project="org/repo",
                ),
                "PRIVATE-TOKEN",
                "",
            ),
        ):
            with self.subTest(collector=collector.__name__):
                shared = "fake-managed-token"
                replacement = "fake-rotated-token"
                kind = CredentialReference.Kind.TOKEN
                first = self.credential(f"{collector.__name__.lower()}-first", kind, token=shared)
                second = self.credential(f"{collector.__name__.lower()}-second", kind, token=shared)
                task.token_env = "UNUSED_MANAGED_CREDENTIAL_FALLBACK"
                requests = []

                def respond(request):
                    self.assertNotIn(shared, str(request.url))
                    self.assertNotIn(replacement, str(request.url))
                    if request.url.path == "/user":
                        return httpx.Response(200, json={"id": 41})
                    etag = request.headers.get("If-None-Match")
                    requests.append((request.headers.get(header), etag))
                    if etag is not None:
                        return httpx.Response(304)
                    return httpx.Response(200, json=[], headers={"ETag": '"fixture"'})

                with httpx.Client(transport=httpx.MockTransport(respond)) as http:
                    client = collector(http)
                    task.token_credential = first
                    client.scan(task, tag)
                    client.scan(task, tag)
                    task.token_credential = second
                    client.scan(task, tag)
                    second.encrypted_data = encrypt_managed_credential({"token": replacement})
                    second.save(update_fields=["encrypted_data"])
                    client.scan(task, tag)
                    with override_settings(CREDENTIAL_KEY=Fernet.generate_key()), self.assertRaises(SourceError) as err:
                        client.scan(task, tag)
                    self.assertEqual(err.exception.category, "configuration")
                    self.assertNotIn(replacement, str(err.exception))

                self.assertEqual(
                    requests,
                    [
                        (prefix + shared, None), (prefix + shared, '"fixture"'),
                        (prefix + shared, None), (prefix + replacement, None),
                    ],
                )

    def test_git_https_accepts_managed_account_without_a_separate_token(self):
        username, password = "fake-managed-user", "fake-managed-password"
        account = self.credential("git-account", CredentialReference.Kind.ACCOUNT, username=username, password=password)
        task = MonitorTask(
            source=MonitorTask.Source.GIT, git_auth=MonitorTask.GitAuth.HTTPS_TOKEN,
            git_remote_url="https://code.example.test/org/repo.git", git_username_credential=account,
        )
        client = GitRemoteClient()

        def check(args, env, cwd):
            self.assertNotIn(username, " ".join(args))
            self.assertNotIn(password, " ".join(args))
            self.assertEqual(env["RELEASE_SENTINEL_GIT_HOST"], "code.example.test")
            self.assertEqual(env["RELEASE_SENTINEL_GIT_USER"], username)
            self.assertEqual(env["RELEASE_SENTINEL_GIT_TOKEN"], password)
            return b"", b"", 0

        with patch.object(client, "_run", side_effect=check) as run:
            self.assertEqual(client.scan(task, Detection(kind=Detection.Kind.TAG)), [])
        run.assert_called_once()

    def test_git_ssh_materializes_private_key_with_owner_permissions_and_cleans_it(self):
        private_key = Ed25519PrivateKey.generate().private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption())
        pasted = private_key.decode("ascii").rstrip("\n").replace("\n", "\r\n")
        credential = self.credential("git-ssh", CredentialReference.Kind.SSH_KEY, private_key=pasted)
        task = MonitorTask(
            source=MonitorTask.Source.GIT, git_auth=MonitorTask.GitAuth.SSH_KEY,
            git_remote_url="ssh://git@code.example.test/org/repo.git", ssh_key_credential=credential,
        )
        client = GitRemoteClient()
        paths = []

        def check(args, env, cwd):
            key = Path(env["RELEASE_SENTINEL_SSH_KEY"])
            paths.append(key)
            self.assertEqual(key.parent, Path(cwd))
            self.assertEqual(S_IMODE(key.stat().st_mode), 0o600)
            self.assertEqual(key.read_bytes(), private_key)
            self.assertNotIn("OPENSSH PRIVATE KEY", " ".join([*args, *env.values()]))
            raise SourceError("network", "fixture error")

        with patch.object(client, "_run", side_effect=check), self.assertRaisesRegex(SourceError, "fixture error"):
            client.scan(task, Detection(kind=Detection.Kind.TAG))
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())
