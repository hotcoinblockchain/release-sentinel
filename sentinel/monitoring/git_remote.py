import os
import re
import signal
import subprocess
from ipaddress import IPv6Address
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit, urlunsplit

from django.conf import settings

from .credentials import resolve_environment
from .models import CredentialReference, Detection
from .source_errors import SourceError


SSH_USERNAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
SCP_ADDRESS = re.compile(
    r"(?P<user>[A-Za-z0-9_][A-Za-z0-9_.-]*)@(?P<host>\[[^\]]+\]|[^:/@]+):(?P<path>.+)"
)
OBJECT_ID = re.compile(rb"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")
INHERITED_ENV = {
    "PATH", "HOME", "USER", "LOGNAME", "TMPDIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH",
    "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY",
}

GIT_CREDENTIAL_HELPER = r"""#!/bin/sh
if [ "$1" != get ]; then
    exit 0
fi
while IFS= read -r line && [ -n "$line" ]; do
    case "$line" in
        protocol=*) protocol=${line#protocol=} ;;
        host=*) host=${line#host=} ;;
    esac
done
if [ "$protocol" = https ] && [ "$host" = "$RELEASE_SENTINEL_GIT_HOST" ]; then
    printf 'username=%s\npassword=%s\n' "$RELEASE_SENTINEL_GIT_USER" "$RELEASE_SENTINEL_GIT_TOKEN"
fi
"""

SSH_WRAPPER = r"""#!/bin/sh
if [ -n "$RELEASE_SENTINEL_SSH_KEY" ]; then
    exec ssh -F /dev/null -oBatchMode=yes -oStrictHostKeyChecking=yes \
        -oIdentitiesOnly=yes -oIdentityAgent=none -i "$RELEASE_SENTINEL_SSH_KEY" "$@"
fi
exec ssh -F /dev/null -oBatchMode=yes -oStrictHostKeyChecking=yes -oIdentityFile=none "$@"
"""


def _format_host(host):
    if ":" in host:
        if "%" in host:
            raise ValueError("Scoped IPv6 addresses are unsupported")
        return f"[{IPv6Address(host)}]"
    host = host.encode("idna").decode("ascii").lower()
    if not all(DNS_LABEL.fullmatch(label) for label in host.removesuffix(".").split(".")):
        raise ValueError("Invalid Git host")
    return host


def normalize_git_remote(value):
    """Normalize host and scheme, keeping the case and semantics of the repository path."""
    if not isinstance(value, str):
        raise ValueError("Use an HTTPS or SSH repository address")
    value = value.strip()
    if not value or any(character.isspace() or not character.isprintable() for character in value):
        raise ValueError("Use an HTTPS or SSH repository address")
    if any(character in value for character in "\\?#\x7f"):
        raise ValueError("Git addresses cannot contain a query, fragment, or backslash")

    if "://" not in value:
        match = SCP_ADDRESS.fullmatch(value)
        if match is None:
            raise ValueError("Use https://, ssh://, or user@host:path")
        host = _format_host(match["host"].removeprefix("[").removesuffix("]"))
        _validate_ssh_path(match["path"])
        return f"{match['user']}@{host}:{match['path']}"

    url = urlsplit(value)
    if url.scheme not in {"https", "ssh"} or not url.hostname or not url.path.strip("/"):
        raise ValueError("Git address must specify an HTTPS or SSH host and repository path")
    if url.password is not None or (url.scheme == "https" and url.username is not None):
        raise ValueError("Supply Git credentials using environment references")
    if re.search(r"%(?![0-9A-Fa-f]{2})", url.path):
        raise ValueError("Invalid Git repository path encoding")
    path = unquote(url.path, errors="strict")
    if any(not character.isprintable() for character in path):
        raise ValueError("Invalid Git repository path")

    host = _format_host(url.hostname)
    port = url.port
    if port == 0 or url.netloc.endswith(":"):
        raise ValueError("Invalid Git port")
    default_port = 443 if url.scheme == "https" else 22
    authority = f"{host}:{port}" if port and port != default_port else host
    if url.scheme == "ssh":
        _validate_ssh_path(path)
        if url.username is not None:
            if not SSH_USERNAME.fullmatch(url.username):
                raise ValueError("Invalid SSH user")
            authority = f"{url.username}@{authority}"
    return urlunsplit((url.scheme, authority, url.path, "", ""))


def _validate_ssh_path(path):
    if any(character in path for character in "'\"`$;|&<>\\"):
        raise ValueError("Invalid SSH repository path")


def git_transport(value):
    return "https" if value.startswith("https://") else "ssh"


def _required_environment(name, credential, *, reference=None, kind=None):
    value = resolve_environment(reference, name, kind=kind, purpose=credential)
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise SourceError("configuration", f"Invalid {credential} environment value")
    return value


def _write_helper(directory, name, contents):
    path = Path(directory, name)
    path.write_text(contents, encoding="utf-8")
    path.chmod(0o700)
    return str(path)


def _git_environment(task, remote, directory):
    env = {name: value for name, value in os.environ.items() if name in INHERITED_ENV}
    transport = git_transport(remote)
    env.update({
        "LC_ALL": "C",
        "GIT_CEILING_DIRECTORIES": str(Path(directory).resolve().parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": transport,
    })
    config = [("credential.helper", ""), ("http.followRedirects", "false"), ("http.sslVerify", "true")]

    if transport == "https":
        if task.git_auth == "https_token":
            env.update({
                "RELEASE_SENTINEL_GIT_HOST": urlsplit(remote).netloc,
                "RELEASE_SENTINEL_GIT_USER": _required_environment(
                    task.git_username_env, "Git username", reference=task.git_username_credential,
                    kind=CredentialReference.Kind.USERNAME,
                ),
                "RELEASE_SENTINEL_GIT_TOKEN": _required_environment(
                    task.token_env, "Git token", reference=task.token_credential,
                    kind=CredentialReference.Kind.TOKEN,
                ),
                "RELEASE_SENTINEL_GIT_HELPER": _write_helper(directory, "git-credential", GIT_CREDENTIAL_HELPER),
            })
            config.append(("credential.helper", '!exec "$RELEASE_SENTINEL_GIT_HELPER"'))
        elif task.git_auth != "anonymous":
            raise SourceError("configuration", "HTTPS Git requires anonymous or username/token authentication")
    else:
        _configure_ssh(task, env, directory)

    env["GIT_CONFIG_COUNT"] = str(len(config))
    for index, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def _configure_ssh(task, env, directory):
    if task.git_auth == "ssh_agent":
        env["SSH_AUTH_SOCK"] = _required_environment("SSH_AUTH_SOCK", "SSH agent socket")
    elif task.git_auth == "ssh_key":
        value = _required_environment(
            task.ssh_key_env, "SSH key path", reference=task.ssh_key_credential, kind=CredentialReference.Kind.SSH_KEY,
        )
        try:
            path = Path(value).expanduser().resolve()
            if not path.is_file() or not os.access(path, os.R_OK):
                raise ValueError
        except (OSError, ValueError, RuntimeError):
            raise SourceError("configuration", "Configured SSH key file is not readable") from None
        env["RELEASE_SENTINEL_SSH_KEY"] = str(path)
    else:
        raise SourceError("configuration", "SSH Git requires an SSH agent or key file")

    # Keep Git's SSH argv separate from the key path and prevent interactive prompts.
    env.update({
        "GIT_SSH": _write_helper(directory, "git-ssh", SSH_WRAPPER),
        "GIT_SSH_VARIANT": "ssh",
        "SSH_ASKPASS_REQUIRE": "never",
    })


def _stop_process(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.communicate()


def _command_error(status, stderr):
    text = stderr.lower()
    if b"host key verification failed" in text or b"remote host identification has changed" in text:
        return SourceError("host_key", "SSH host key verification failed")
    if any(marker in text for marker in (
        b"authentication failed", b"permission denied", b"access denied", b"could not read username",
        b"could not read password", b"returned error: 401", b"returned error: 403",
    )):
        return SourceError("authorization", "Git remote rejected authentication or access")
    if any(marker in text for marker in (
        b"could not resolve", b"couldn't resolve", b"failed to connect", b"connection reset",
        b"connection refused", b"connection timed out", b"network is unreachable", b"no route to host",
        b"ssl certificate", b"connection closed", b"empty reply", b"tls",
    )):
        return SourceError("network", "Git remote connection failed")
    if any(marker in text for marker in (
        b"repository not found", b"returned error: 404", b"does not appear to be a git repository",
    )):
        return SourceError("resource", "Git remote repository is unavailable")
    return SourceError("command", f"Git ls-remote exited with status {status}")


def _valid_ref(ref):
    return (
        not (ref.endswith(".") or ".." in ref or "@{" in ref)
        and not any(character in ref for character in "~^:?*[\\")
        and not any(ord(character) <= 32 or ord(character) == 127 for character in ref)
        and all(part and not part.startswith(".") and not part.endswith(".lock") for part in ref.split("/"))
    )


def _parse_refs(stdout, prefix, *, tagged=False):
    refs = {}
    if not stdout:
        return refs
    if not stdout.endswith(b"\n"):
        raise SourceError("parse", "Git ls-remote output ended with an incomplete record")
    for line in stdout[:-1].split(b"\n"):
        oid, sep, encoded_ref = line.partition(b"\t")
        try:
            ref = encoded_ref.decode("utf-8")
        except UnicodeDecodeError:
            raise SourceError("parse", "Git ls-remote returned a non-UTF-8 reference") from None
        base_ref = ref.removesuffix("^{}") if tagged else ref
        if (
            not sep or not OBJECT_ID.fullmatch(oid) or not ref.startswith(prefix)
            or ref in refs or not _valid_ref(base_ref)
        ):
            raise SourceError("parse", "Git ls-remote returned an invalid or duplicate reference")
        refs[ref] = oid.decode("ascii").lower()
    return refs


def _parse_tags(stdout):
    prefix = "refs/tags/"
    refs = _parse_refs(stdout, prefix, tagged=True)
    if any(ref.removesuffix("^{}") not in refs for ref in refs if ref.endswith("^{}")):
        raise SourceError("parse", "Git ls-remote returned a peeled tag without its original reference")
    return [
        {"name": ref.removeprefix(prefix), "sha": refs.get(f"{ref}^{{}}", oid), "raw_oid": oid}
        for ref, oid in refs.items() if not ref.endswith("^{}")
    ]


class GitRemoteClient:
    def scan(self, task, detection):
        kind = detection.kind
        if kind not in (Detection.Kind.COMMIT, Detection.Kind.TAG):
            raise SourceError("configuration", "Git remote monitoring supports Commit and Tag only")
        try:
            remote = normalize_git_remote(task.git_remote_url)
        except ValueError:
            raise SourceError("configuration", "Invalid Git remote address") from None

        branch_ref = None
        args = ["git", "ls-remote"]
        if kind == Detection.Kind.COMMIT:
            branch = detection.rules.get("branch")
            if not isinstance(branch, str) or not branch:
                raise SourceError("configuration", "A Git branch name is required for Commit monitoring")
            branch_ref = f"refs/heads/{branch}"
            if not _valid_ref(branch_ref):
                raise SourceError("configuration", "Invalid Git branch name")
            args.extend(("--heads", "--exit-code", "--", remote, branch_ref))
        else:
            args.extend(("--tags", "--", remote))

        try:
            with TemporaryDirectory(prefix="release-sentinel-git-") as directory:
                env = _git_environment(task, remote, directory)
                stdout, stderr, status = self._run(args, env, directory)
        except OSError:
            raise SourceError("command", "Unable to prepare Git execution") from None

        if status:
            if branch_ref and status == 2 and not stdout:
                raise SourceError("branch_missing", "The specified Git branch does not exist")
            raise _command_error(status, stderr)
        if branch_ref:
            oid = _parse_refs(stdout, "refs/heads/").get(branch_ref)
            if oid is None:
                raise SourceError("branch_missing", "The specified Git branch does not exist")
            return {"sha": oid, "message": "", "url": "", "upstream_at": None}
        return _parse_tags(stdout)

    def _run(self, args, env, cwd):
        try:
            process = subprocess.Popen(
                args, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True,
            )
        except FileNotFoundError:
            raise SourceError("git_unavailable", "System Git executable was not found") from None
        except OSError:
            raise SourceError("command", "Unable to start system Git") from None

        with process:
            try:
                stdout, stderr = process.communicate(timeout=settings.GIT_TIMEOUT)
            except subprocess.TimeoutExpired:
                _stop_process(process)
                raise SourceError("timeout", "Git ls-remote timed out") from None
            except BaseException:
                _stop_process(process)
                raise
            return stdout, stderr, process.returncode
