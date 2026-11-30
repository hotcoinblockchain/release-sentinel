import json
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


DISTRIBUTION = "release-sentinel"
BUILD_INFO_FILENAME = "_build_info.json"


@dataclass(frozen=True, slots=True)
class BuildInfo:
    version: str | None
    commit: str | None = None
    built_at: datetime | None = None
    dirty: bool | None = None
    packaged: bool = False


def commit_hash(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        return value
    return None


def checkout_revision(root: Path) -> tuple[str | None, bool | None]:
    if not (root / ".git").exists():
        return None, None

    def git(*args):
        try:
            return subprocess.run(
                ["git", "-C", str(root), *args], env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
                capture_output=True, check=True, timeout=3,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return None

    revision = git("rev-parse", "HEAD")
    commit = commit_hash(revision.decode("ascii", errors="replace").strip()) if revision is not None else None
    if commit is None:
        return None, None
    status = git("status", "--porcelain", "--untracked-files=normal")
    return commit, bool(status) if status is not None else None


def _embedded_build_info(package: Path) -> BuildInfo | None:
    try:
        data = json.loads((package / BUILD_INFO_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("version"), str) or not data["version"]:
        return None

    try:
        built_at = datetime.fromisoformat(data.get("built_at"))
    except (TypeError, ValueError):
        built_at = None
    if built_at is not None and built_at.utcoffset() is None:
        built_at = None
    dirty = data.get("dirty")
    return BuildInfo(
        version=data["version"], commit=commit_hash(data.get("commit")), built_at=built_at,
        dirty=dirty if type(dirty) is bool else None, packaged=True,
    )


def get_build_info() -> BuildInfo:
    package = Path(__file__).resolve().parent
    if (embedded := _embedded_build_info(package)) is not None:
        return embedded

    try:
        with (package.parent / "pyproject.toml").open("rb") as metadata:
            project = tomllib.load(metadata).get("project", {})
    except (OSError, ValueError):
        project = {}
    if isinstance(project, dict) and project.get("name") == DISTRIBUTION and isinstance(project.get("version"), str):
        commit, dirty = checkout_revision(package.parent)
        return BuildInfo(version=project["version"], commit=commit, dirty=dirty)

    try:
        return BuildInfo(version=version(DISTRIBUTION), packaged=True)
    except PackageNotFoundError:
        return BuildInfo(version=None)
