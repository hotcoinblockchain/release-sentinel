"""Validate a built wheel and source distribution before a PyPI publication."""

import argparse
import re
import sys
import tarfile
import tomllib
import zipfile
from email import policy
from email.parser import BytesHeaderParser
from pathlib import Path, PurePosixPath

from packaging.utils import InvalidName, canonicalize_name
from packaging.version import InvalidVersion, Version


RELEASE_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
RUNTIME_FILE = re.compile(r"\.(?:sqlite3?|db)(?:-(?:wal|shm|journal))?$|\.log(?:\.|$)")
KEY_SUFFIXES = {".key", ".p12", ".pem", ".pfx"}
PRIVATE_FILES = {
    ".aws", ".envrc", ".netrc", ".pypirc", ".ssh",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "secrets.json", "credentials.json",
}
ENV_SAMPLES = {".env.example", ".env.sample", ".env.template"}


class ValidationError(ValueError):
    pass


def _check_members(names, artifact):
    for name in names:
        for part in PurePosixPath(name.lower().replace("\\", "/")).parts:
            env_file = part == ".env" or (part.startswith(".env.") and part not in ENV_SAMPLES)
            if (
                env_file
                or part in PRIVATE_FILES
                or part.endswith(".executor.lock")
                or PurePosixPath(part).suffix in KEY_SUFFIXES
                or RUNTIME_FILE.search(part)
            ):
                raise ValidationError(f"{artifact.name} contains a runtime or credential file")


def _metadata(raw, artifact):
    metadata = BytesHeaderParser(policy=policy.default).parsebytes(raw)
    names = metadata.get_all("Name", [])
    versions = metadata.get_all("Version", [])
    if metadata.defects or len(names) != 1 or len(versions) != 1:
        raise ValidationError(f"{artifact.name} must contain exactly one Name and Version field")
    try:
        name = canonicalize_name(str(names[0]), validate=True)
        version = Version(str(versions[0]))
    except (InvalidName, InvalidVersion) as exc:
        raise ValidationError(f"{artifact.name} contains an invalid distribution name or PEP 440 version") from exc
    if version.local is not None:
        raise ValidationError(f"{artifact.name} contains a local PEP 440 version")
    return name, str(versions[0])


def _wheel_metadata(path):
    with zipfile.ZipFile(path) as package:
        entries = package.infolist()
        _check_members((entry.filename for entry in entries), path)
        matches = []
        for entry in entries:
            parts = PurePosixPath(entry.filename).parts
            if len(parts) == 2 and parts[0].endswith(".dist-info") and parts[1] == "METADATA":
                matches.append(entry)
        if len(matches) != 1 or matches[0].is_dir():
            raise ValidationError(f"{path.name} must contain exactly one .dist-info/METADATA file")
        return _metadata(package.read(matches[0]), path)


def _sdist_metadata(path):
    with tarfile.open(path, mode="r:gz") as package:
        entries = package.getmembers()
        _check_members((entry.name for entry in entries), path)
        matches = []
        for entry in entries:
            parts = PurePosixPath(entry.name).parts
            if len(parts) == 2 and parts[1] == "PKG-INFO":
                matches.append(entry)
        if len(matches) != 1 or not matches[0].isfile():
            raise ValidationError(f"{path.name} must contain exactly one top-level PKG-INFO file")
        with package.extractfile(matches[0]) as metadata:
            return _metadata(metadata.read(), path)


def validate_dist(dist_dir, project_file, event, ref_type, ref_name):
    if event not in {"push", "workflow_dispatch"} or ref_type not in {"branch", "tag"} or not ref_name:
        raise ValidationError("Invalid release event or Git ref")
    release_tag = ref_type == "tag" and RELEASE_TAG.fullmatch(ref_name)
    if event == "push" and not release_tag:
        raise ValidationError("A push release requires a tag in the exact format vMAJOR.MINOR.PATCH")

    with project_file.open("rb") as source:
        project = tomllib.load(source).get("project", {})
    project_name = project.get("name") if isinstance(project, dict) else None
    if not isinstance(project_name, str):
        raise ValidationError("pyproject.toml must declare project.name")
    try:
        expected_name = canonicalize_name(project_name, validate=True)
    except InvalidName as exc:
        raise ValidationError("pyproject.toml contains an invalid project.name") from exc

    contents = list(dist_dir.iterdir())
    wheels = [path for path in contents if path.name.endswith(".whl")]
    sdists = [path for path in contents if path.name.endswith(".tar.gz")]
    if (
        len(contents) != 2
        or len(wheels) != 1
        or len(sdists) != 1
        or any(not path.is_file() or path.is_symlink() for path in contents)
    ):
        raise ValidationError("The distribution directory must contain exactly one wheel and one .tar.gz sdist")

    wheel_name, wheel_version = _wheel_metadata(wheels[0])
    sdist_name, sdist_version = _sdist_metadata(sdists[0])
    if wheel_name != expected_name or sdist_name != expected_name:
        raise ValidationError(f"Both distribution names must match project.name ({expected_name})")
    if wheel_version != sdist_version:
        raise ValidationError("The wheel and sdist Version strings must match exactly")
    if release_tag and wheel_version != ref_name[1:]:
        raise ValidationError(f"The artifact version must match the tag version exactly ({ref_name[1:]})")
    return expected_name, str(Version(wheel_version))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, required=True)
    parser.add_argument("--project-file", type=Path, default=Path("pyproject.toml"))
    parser.add_argument("--event", choices=("push", "workflow_dispatch"), required=True)
    parser.add_argument("--ref-type", choices=("branch", "tag"), required=True)
    parser.add_argument("--ref-name", required=True)
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args(argv)
    try:
        name, version = validate_dist(args.dist_dir, args.project_file, args.event, args.ref_type, args.ref_name)
        if args.github_output is not None:
            with args.github_output.open("a", encoding="utf-8") as output:
                output.write(f"name={name}\nversion={version}\n")
    except (ValueError, OSError, tarfile.TarError, zipfile.BadZipFile) as exc:
        print(f"Distribution validation failed: {exc}", file=sys.stderr)
        return 1
    print(f"Validated {name} {version} (wheel and sdist)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
