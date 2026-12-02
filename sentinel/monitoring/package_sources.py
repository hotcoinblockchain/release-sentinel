import re
from collections import Counter
from fnmatch import fnmatchcase
from functools import partial
from urllib.parse import quote
from xml.etree import ElementTree

from django.views.decorators.debug import sensitive_variables
from packaging.utils import canonicalize_version, parse_sdist_filename, parse_wheel_filename
from packaging.version import Version

from .credentials import decrypt_secret
from .http_cache import cache_key
from .http_utils import date_field, object_payload
from .registry_config import (
    DEFAULT_NPM_REGISTRY,
    normalize_maven_coordinate,
    normalize_npm_name,
    normalize_npm_registry,
    normalize_pypi_name,
    normalize_registry_rules,
    normalize_registry_token,
)
from .registry_http import RegistryHTTP
from .source_errors import SourceError
from .version_selection import newest_comparable_version


PYPI_INDEX = "https://pypi.org/simple/"
PYPI_ACCEPT = "application/vnd.pypi.simple.v1+json"
NPM_ACCEPT = "application/vnd.npm.install-v1+json, application/json;q=0.8"
MAVEN_CENTRAL = "https://repo.maven.apache.org/maven2/"
MAVEN_ACCEPT = "application/xml, text/xml;q=0.8"

_NUMBER = r"(?:0|[1-9][0-9]*)"
_PRERELEASE_ID = rf"(?:{_NUMBER}|[0-9]*[A-Za-z-][A-Za-z0-9-]*)"
_SEMVER = re.compile(
    rf"(?P<core>{_NUMBER}\.{_NUMBER}\.{_NUMBER})"
    rf"(?:-(?P<pre>{_PRERELEASE_ID}(?:\.{_PRERELEASE_ID})*))?"
    r"(?:\+[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?"
)
_XML_DTD = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_SNAPSHOT_SUFFIX = re.compile(r"(?:-SNAPSHOT|-[0-9]{8}\.[0-9]{6}-[0-9]+)$", re.IGNORECASE)
_MAVEN_RELEASE_ALIAS = re.compile(r"[._-](?:final|ga|release)\Z", re.IGNORECASE)
_RECORD_FIELDS = ("key", "value", "url", "upstream_at")
_VERSION_FLAGS = ("no_files", "yanked", "prerelease", "snapshot")


def _source_record(value, url, *, key=None, upstream_at=None, flags=()):
    return {"key": key or value, "value": value, "url": url, "upstream_at": upstream_at, "flags": list(flags)}


def _valid_metadata(metadata):
    if not isinstance(metadata, dict) or not isinstance(metadata.get("items"), list):
        return False
    count, excluded = metadata.get("received"), metadata.get("excluded")
    if type(count) is not int or count < len(metadata["items"]) or not isinstance(excluded, dict):
        return False
    if any(not isinstance(key, str) or type(value) is not int or value < 0 for key, value in excluded.items()):
        return False
    for item in metadata["items"]:
        if not isinstance(item, dict) or any(
            not isinstance(item.get(key), str) or not item[key] for key in ("key", "value", "url")
        ):
            return False
        if not item["url"].startswith(("http://", "https://")) or "upstream_at" not in item:
            return False
        if item["upstream_at"] is not None and _optional_timestamp(item["upstream_at"]) is None:
            return False
        flags = item.get("flags")
        if not isinstance(flags, list) or any(flag not in _VERSION_FLAGS for flag in flags):
            return False
    return len({item["key"] for item in metadata["items"]}) == len(metadata["items"])


def _report(mode, metadata, cached, records, excluded):
    return {
        "mode": mode, "records": [{key: row[key] for key in _RECORD_FIELDS} for row in records],
        "received": metadata["received"], "excluded": dict(excluded), "cached": cached, "complete": True,
    }


def _collection(metadata, cached, rules):
    exclude_flags = {"no_files", "snapshot"}
    if not rules.get("include_prereleases"):
        exclude_flags.add("prerelease")
    if not rules.get("include_yanked"):
        exclude_flags.add("yanked")
    include, exclude = rules["include"], rules["exclude"]
    excluded = Counter(metadata["excluded"])
    observed = []
    for row in metadata["items"]:
        reason = next((flag for flag in row["flags"] if flag in exclude_flags), None)
        value = row["value"]
        if reason is None and ((include and not fnmatchcase(value, include)) or (exclude and fnmatchcase(value, exclude))):
            reason = "name_filter"
        if reason is None:
            observed.append(row)
        else:
            excluded[reason] += 1
    return _report("new", metadata, cached, observed, excluded)


def _npm_version_order(value):
    if (version := _SEMVER.fullmatch(value)) is None:
        return None
    core = tuple((len(component), component) for component in version["core"].split("."))
    prerelease = version["pre"]
    identifiers = tuple(
        (False, len(identifier), identifier) if identifier.isdigit() else (True, 0, identifier)
        for identifier in prerelease.split(".")
    ) if prerelease else ()
    return core, prerelease is None, identifiers


def newest_package_version_key(source, result):
    records = result["records"]
    if source == "npm":
        newest = max((
            (rank, "+" not in row["value"], row["key"])
            for row in records if (rank := _npm_version_order(row["value"])) is not None
        ), default=None)
        return newest[-1] if newest else None

    names = {row["value"]: row["key"] for row in records}
    if source == "maven":
        for hint in result.get("preferred_versions", ()):
            if hint in names:
                return names[hint]

        comparable = {}
        for name in sorted(names):
            comparable.setdefault(_MAVEN_RELEASE_ALIAS.sub("", name), name)
        selected = newest_comparable_version(comparable)
        return names[comparable[selected]] if selected is not None else None

    return names.get(newest_comparable_version(names))


def _parse_failure(source, received, excluded):
    return SourceError(
        "parse", f"{source} 元数据没有可识别的版本信息。",
        preview={"received": received, "excluded": dict(excluded), "complete": False},
    )


def _parse_pypi(response, project):
    metadata = object_payload(response.json())
    versions, files = metadata.get("versions", []), metadata.get("files")
    if not isinstance(versions, list) or not isinstance(files, list):
        raise ValueError("Invalid PyPI Simple Index metadata")
    if "name" in metadata and (not isinstance(metadata["name"], str) or normalize_pypi_name(metadata["name"]) != project):
        raise ValueError("Incorrect PyPI project")

    excluded = Counter()
    known = {}
    for value in versions:
        try:
            version = Version(value)
            key = canonicalize_version(version)
        except (TypeError, ValueError):
            excluded["invalid_version"] += 1
            continue
        # Prefer the advertised spelling over the filename's version for project links.
        if key not in known or str(version) < str(known[key]):
            known[key] = version

    availability = {}
    for file in files:
        try:
            filename = object_payload(file)["filename"]
            if not isinstance(filename, str) or "/" in filename or "\\" in filename:
                raise ValueError
            if filename.endswith(".whl"):
                filename_project, version, _, _ = parse_wheel_filename(filename)
            else:
                filename_project, version = parse_sdist_filename(filename)
            yanked = file.get("yanked", False)
            if filename_project != project or not isinstance(yanked, (bool, str)):
                raise ValueError
            key = canonicalize_version(version)
        except (KeyError, TypeError, ValueError):
            excluded["unrecognized_file"] += 1
            continue
        known.setdefault(key, version)
        availability[key] = availability.get(key, False) or yanked is False

    received = len(known) + excluded["invalid_version"]
    if (files and not availability) or (versions and not known):
        raise _parse_failure("PyPI", received, excluded)

    items = []
    for key, version in known.items():
        value = str(version)
        flags = []
        if key not in availability:
            flags.append("no_files")
        elif not availability[key]:
            flags.append("yanked")
        if version.is_prerelease or version.is_devrelease:
            flags.append("prerelease")
        url = f"https://pypi.org/project/{project}/{quote(value, safe='')}/"
        items.append(_source_record(value, url, key=key, flags=flags))
    return {"items": items, "excluded": dict(excluded), "received": received}


class PyPIClient:
    def __init__(self, http):
        self.http = http

    def scan(self, task, detection, *, preview=False):
        try:
            project = normalize_pypi_name(task.registry_target)
            rules = normalize_registry_rules("pypi", detection.rules)
        except ValueError as error:
            raise SourceError("configuration", str(error)) from None

        auth_context = cache_key([getattr(task, "proxy_id", None)])
        http = RegistryHTTP(self.http, "pypi", auth_context=auth_context, preview=preview)
        metadata, cached = http.read(
            f"{PYPI_INDEX}{project}/", parse=partial(_parse_pypi, project=project),
            headers={"Accept": PYPI_ACCEPT}, validate=_valid_metadata,
        )
        return _collection(metadata, cached, rules)


def _optional_timestamp(value):
    try:
        return date_field(value)
    except (ValueError, OverflowError):
        return None


def _parse_npm(response, name, details):
    metadata = object_payload(response.json())
    versions = object_payload(metadata.get("versions"))
    if "name" in metadata and metadata["name"] != name:
        raise ValueError("Incorrect npm package")
    tags = metadata.get("dist-tags")
    time = metadata.get("time")
    times = time if isinstance(time, dict) else {}

    excluded = Counter()
    items = []
    for value, record in versions.items():
        match = _SEMVER.fullmatch(value)
        if match is None or not isinstance(record, dict) or record.get("version", value) != value:
            excluded["invalid_version"] += 1
            continue
        flags = ("prerelease",) if match.group("pre") is not None else ()
        url = details if isinstance(details, str) else details(value)
        items.append(_source_record(value, url, upstream_at=_optional_timestamp(times.get(value)), flags=flags))
    if versions and not items:
        raise _parse_failure("npm", len(versions), excluded)
    return {
        "items": items, "excluded": dict(excluded), "received": len(versions),
        "tags": {key: value for key, value in tags.items() if isinstance(value, str)} if isinstance(tags, dict) else None,
    }


def _valid_npm_metadata(metadata):
    if not _valid_metadata(metadata) or "tags" not in metadata:
        return False
    tags = metadata["tags"]
    return tags is None or (isinstance(tags, dict) and all(isinstance(value, str) for value in tags.values()))


def _npm_details(name, version):
    return f"https://www.npmjs.com/package/{quote(name, safe='@/')}/v/{quote(version, safe='')}"


class NpmClient:
    def __init__(self, http):
        self.http = http

    @sensitive_variables("token", "headers")
    def scan(self, task, detection, *, preview=False):
        try:
            name = normalize_npm_name(task.registry_target)
            registry = normalize_npm_registry(task.registry_url)
            rules = normalize_registry_rules("npm", detection.rules)
            auth = task.registry_auth
            if auth not in ("anonymous", "token"):
                raise ValueError("npm Registry 认证方式无效。")
            if auth == "token" and not task.registry_token_encrypted:
                raise ValueError("请输入 npm Registry 访问令牌。")
            token = normalize_registry_token(decrypt_secret(task.registry_token_encrypted)) if auth == "token" else ""
        except ValueError as error:
            raise SourceError("configuration", str(error)) from None

        url = registry + quote(name, safe="@")
        details = partial(_npm_details, name) if registry == DEFAULT_NPM_REGISTRY else url
        headers = {"Accept": NPM_ACCEPT}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        auth_context = cache_key([getattr(task, "proxy_id", None), auth, token])
        http = RegistryHTTP(self.http, "npm", auth_context=auth_context, preview=preview)
        metadata, cached = http.read(
            url, parse=partial(_parse_npm, name=name, details=details), headers=headers, validate=_valid_npm_metadata,
        )
        if rules["mode"] == "new":
            return _collection(metadata, cached, rules)

        tag = rules["tag"]
        version = (metadata["tags"] or {}).get(tag)
        record = next((item for item in metadata["items"] if item["key"] == version), None)
        if record is None:
            message = "缺少指定的 npm dist-tag。" if version is None else "npm dist-tag 指向不存在或无效的版本。"
            raise SourceError("resource", message, preview=_report("dist_tag", metadata, cached, [], metadata["excluded"]))
        return _report("dist_tag", metadata, cached, [record], metadata["excluded"])


def _parse_maven(response, group, artifact, root_url):
    try:
        content = response.content.decode("utf-8-sig")
        if "\x00" in content or _XML_DTD.search(content):
            raise ValueError
        root = ElementTree.fromstring(content)
    except (ValueError, ElementTree.ParseError):
        raise SourceError("parse", "Maven Central 的 XML 元数据无效。") from None
    versions = root.find("{*}versioning/{*}versions")
    if root.tag.rsplit("}", 1)[-1] != "metadata" or versions is None:
        raise ValueError("Expected Maven artifact-level version metadata")
    for field, expected in (("groupId", group), ("artifactId", artifact)):
        declared = root.findtext(f"{{*}}{field}")
        if declared is not None and declared.strip() != expected:
            raise ValueError("Incorrect Maven artifact coordinates")

    excluded = Counter()
    items = {}
    entries = versions.findall("{*}version")
    for entry in entries:
        value = (entry.text or "").strip()
        if len(entry) or not value or value in (".", "..") or re.search(r"[/\\\r\n\t]", value):
            excluded["invalid_version"] += 1
            continue
        flags = ("snapshot",) if _SNAPSHOT_SUFFIX.search(value) else ()
        items[value] = _source_record(value, f"{root_url}{quote(value, safe='')}/", flags=flags)
    if (entries and not items) or (len(versions) and not entries):
        raise _parse_failure("Maven Central", len(versions), excluded)
    return {
        "items": list(items.values()), "excluded": dict(excluded), "received": len(entries),
        "release": (root.findtext("{*}versioning/{*}release") or "").strip(),
        "latest": (root.findtext("{*}versioning/{*}latest") or "").strip(),
    }


def _valid_maven_metadata(metadata):
    return _valid_metadata(metadata) and all(isinstance(metadata.get(key, ""), str) for key in ("release", "latest"))


class MavenCentralClient:
    def __init__(self, http):
        self.http = http

    def scan(self, task, detection, *, preview=False):
        try:
            group, artifact = normalize_maven_coordinate(task.maven_group, task.registry_target)
            rules = normalize_registry_rules("maven", detection.rules)
        except ValueError as error:
            raise SourceError("configuration", str(error)) from None

        root_url = f"{MAVEN_CENTRAL}{group.replace('.', '/')}/{artifact}/"
        auth_context = cache_key([getattr(task, "proxy_id", None)])
        http = RegistryHTTP(self.http, "maven", auth_context=auth_context, preview=preview)
        metadata, cached = http.read(
            root_url + "maven-metadata.xml", parse=partial(_parse_maven, group=group, artifact=artifact, root_url=root_url),
            headers={"Accept": MAVEN_ACCEPT}, validate=_valid_maven_metadata,
        )
        result = _collection(metadata, cached, rules)
        result["preferred_versions"] = tuple(metadata.get(key, "") for key in ("release", "latest"))
        return result
