import base64
from fnmatch import fnmatchcase
import re
from urllib.parse import urlencode
from urllib.request import parse_http_list

import httpx
from django.conf import settings
from django.views.decorators.debug import sensitive_variables
from packaging.version import InvalidVersion, Version

from .credentials import decrypt_secret
from .http_cache import cache_key
from .registry_config import (
    normalize_docker_repository, normalize_docker_tag, normalize_docker_username,
    normalize_registry_rules, normalize_registry_token,
)
from .registry_http import RegistryHTTP
from .source_errors import SourceError


REGISTRY_URL = "https://registry-1.docker.io"
AUTH_URL = "https://auth.docker.io/token"
AUTH_SERVICE = "registry.docker.io"
TAG_PAGE_SIZE = 100
MANIFEST_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
MANIFEST_ACCEPT = ", ".join(MANIFEST_TYPES)
_DIGEST = re.compile(r"(?:sha256:[0-9a-f]{64}|sha512:[0-9a-f]{128})")
_BEARER_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")
_LINK = re.compile(r"<([^<>]+)>\s*(;.*)")
_RELATION = re.compile(r';\s*rel\s*=\s*(?:"([^"]*)"|([^;\s]+))', re.IGNORECASE)


class DockerHubClient:
    def __init__(self, http):
        self.http = http

    @sensitive_variables("password")
    def scan(self, task, detection, *, preview=False):
        try:
            repository = normalize_docker_repository(task.registry_target)
            rules = normalize_registry_rules("docker", detection.rules)
            username, password = docker_credentials(task)
        except (TypeError, AttributeError, ValueError):
            raise SourceError("configuration", "Docker Hub 仓库、检测规则或认证配置无效。") from None
        auth_context = cache_key(["docker-hub", getattr(task, "proxy_id", None), username, password])
        registry = RegistryHTTP(self.http, "docker", auth_context=auth_context, preview=preview)
        request = DockerRepositoryRequest(registry, repository, username, password)
        if rules["mode"] == "digest":
            return scan_digest(registry, request, repository, rules["tag"])
        return scan_tags(registry, request, repository, rules)


def docker_credentials(task):
    if task.registry_auth == "anonymous":
        return "", ""
    if task.registry_auth != "token" or not task.registry_token_encrypted:
        raise ValueError("invalid Docker Hub authentication configuration")
    return (
        normalize_docker_username(task.registry_username),
        normalize_registry_token(decrypt_secret(task.registry_token_encrypted)),
    )


def challenge_parameters(response):
    bearer_headers = []
    for header in response.headers.get_list("www-authenticate"):
        pieces = header.split(None, 1)
        if len(pieces) == 2 and pieces[0].lower() == "bearer":
            bearer_headers.append(pieces[1])
    if len(bearer_headers) != 1:
        return {}
    challenge = {}
    for part in parse_http_list(bearer_headers[0]):
        key, separator, value = part.partition("=")
        key, value = key.strip().lower(), value.strip()
        if not separator or not key or not value or key in challenge:
            return {}
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        challenge[key] = value
    return challenge


class DockerRepositoryRequest:
    @sensitive_variables("password", "encoded")
    def __init__(self, registry, repository, username, password):
        self.registry = registry
        self.scope = f"repository:{repository}:pull"
        self.basic = ""
        if password:
            encoded = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
            self.basic = f"Basic {encoded}"
        self.bearer = ""
        self.exchanges = 0

    @sensitive_variables("outgoing", "response")
    def __call__(self, method, url, headers):
        while True:
            outgoing = dict(headers)
            if self.bearer:
                outgoing["Authorization"] = f"Bearer {self.bearer}"
            response = self.registry.request(method, url, headers=outgoing)
            if response.status_code != 401:
                return response
            if self.exchanges == 2:
                raise SourceError("authorization", "Docker Hub Registry 拒绝了刷新后的读取令牌。")
            self.exchange(response)

    @sensitive_variables("headers", "response", "payload", "token")
    def exchange(self, response):
        challenge = challenge_parameters(response)
        if (
            challenge.get("realm") != AUTH_URL
            or challenge.get("service") != AUTH_SERVICE
            or challenge.get("scope") != self.scope
        ):
            raise SourceError("authorization", "Docker Hub Registry 返回了无法验证的读取令牌认证挑战。")
        self.exchanges += 1
        headers = {"Accept": "application/json"}
        if self.basic:
            headers["Authorization"] = self.basic
        response = self.registry.request(
            "GET", AUTH_URL, headers=headers, params={"service": AUTH_SERVICE, "scope": self.scope},
        )
        self.registry.require_success(response)
        try:
            payload = response.json()
        except (ValueError, OverflowError):
            raise SourceError("parse", "Docker Hub 令牌服务返回了无效的响应。") from None
        token = (payload.get("token") or payload.get("access_token")) if isinstance(payload, dict) else None
        if not isinstance(token, str) or len(token) > 16384 or not _BEARER_TOKEN.fullmatch(token):
            raise SourceError("parse", "Docker Hub 令牌服务未返回有效的读取令牌。")
        self.bearer = token


def docker_tag_url(repository, tag):
    namespace, name = repository.split("/")
    location = f"_/{name}" if namespace == "library" else f"r/{repository}"
    return f"https://hub.docker.com/{location}/tags?{urlencode({'name': tag})}"


def record(repository, tag, value):
    return {"key": tag, "value": value, "url": docker_tag_url(repository, tag), "upstream_at": None}


def _version_tag_key(tag):
    prefix = tag
    while prefix:
        try:
            version = Version(prefix)
        except InvalidVersion:
            # Platform variants such as 1.2.3-alpine can share an upstream version.
            prefix = prefix[:max(prefix.rfind("-"), prefix.rfind("_"), 0)]
        else:
            return version, len(version.release), prefix == tag, tag
    return None


def newest_docker_version_tag(tags):
    best = max(filter(None, map(_version_tag_key, tags)), default=None)
    return best[-1] if best else None


def scan_result(mode, records, received, excluded, cached):
    return {
        "mode": mode, "records": records, "received": received,
        "excluded": excluded, "cached": cached, "complete": True,
    }


def scan_digest(registry, request, repository, tag):
    url = f"{REGISTRY_URL}/v2/{repository}/manifests/{tag}"
    headers = {"Accept": MANIFEST_ACCEPT}

    def parse(response):
        digest = response.headers.get("docker-content-digest", "")
        media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if not _DIGEST.fullmatch(digest) or (media_type and media_type not in MANIFEST_TYPES):
            raise SourceError("parse", "Docker Hub 未返回可验证的顶层 Manifest 摘要。")
        return {"digest": digest}

    def validate(cached):
        return (
            isinstance(cached, dict) and isinstance(cached.get("digest"), str)
            and bool(_DIGEST.fullmatch(cached["digest"]))
        )

    payload, cached = registry.read(
        url, parse=parse, headers=headers, method="HEAD", validate=validate,
        request=lambda conditional: request("HEAD", url, {**headers, **conditional}),
    )
    return scan_result("digest", [record(repository, tag, payload["digest"])], 1, {}, cached)


def exact_tag(value):
    return isinstance(value, str) and normalize_docker_tag(value) == value


def next_tag_page(url, target):
    if (
        not target or "#" in target or "\\" in target
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in target)
    ):
        raise ValueError("invalid continuation target")
    continuation = url.join(target)
    if (
        continuation.scheme != "https" or continuation.host != "registry-1.docker.io"
        or continuation.port is not None or continuation.userinfo
        or continuation.raw_path.split(b"?", 1)[0] != url.raw_path.split(b"?", 1)[0]
    ):
        raise ValueError("unexpected continuation target")
    pairs = continuation.params.multi_items()
    query = dict(pairs)
    if len(query) != len(pairs) or query.keys() - {"last", "n"} or not exact_tag(query.get("last")):
        raise ValueError("invalid continuation query")
    if "n" in query and not re.fullmatch(r"[1-9][0-9]{0,5}", query["n"]):
        raise ValueError("invalid continuation page size")
    return str(continuation)


def link_next(response, url):
    headers = response.headers.get_list("link")
    if not headers:
        return None
    links = []
    for header in headers:
        for item in parse_http_list(header):
            match = _LINK.fullmatch(item)
            if not match:
                raise SourceError("pagination", "Docker Hub Tag 分页返回了无效的链接格式。")
            target, parameters = match.groups()
            relations = list(_RELATION.finditer(parameters))
            if len(relations) != 1:
                raise SourceError("pagination", "Docker Hub Tag 分页返回了无效的链接关系。")
            if "next" in (relations[0][1] or relations[0][2] or "").lower().split():
                links.append(target)
    if not links:
        return ""
    if len(links) > 1:
        raise SourceError("pagination", "Docker Hub Tag 分页缺少可唯一识别的下一页链接。")
    try:
        return next_tag_page(url, links[0])
    except (ValueError, httpx.InvalidURL):
        raise SourceError("pagination", "Docker Hub Tag 分页返回了无效的下一页链接。") from None


def tag_page(registry, request, url, repository):
    parsed_url = httpx.URL(url)

    def validate(cached):
        if not isinstance(cached, dict) or not isinstance(cached.get("tags"), list):
            return False
        target = cached.get("next")
        try:
            return all(exact_tag(tag) for tag in cached["tags"]) and (
                isinstance(target, str) and (not target or next_tag_page(parsed_url, target) == target)
            )
        except (ValueError, httpx.InvalidURL):
            return False

    def parse(response):
        result = response.json()
        if not isinstance(result, dict) or result.get("name") != repository or "tags" not in result:
            raise ValueError("invalid tag page shape")
        tags = result["tags"] if result["tags"] is not None else []
        payload = {"tags": tags, "next": link_next(response, parsed_url) or ""}
        if not validate(payload):
            raise ValueError("invalid tag page shape")
        return payload

    def reuse(cached, response):
        continuation = link_next(response, parsed_url)
        if continuation is not None:
            return {**cached, "next": continuation}
        # A full terminal page can gain a next link with the same page body.
        page_size = parsed_url.params.get("n")
        if not cached["next"] and (page_size is None or len(cached["tags"]) >= int(page_size)):
            return None
        return cached

    headers = {"Accept": "application/json"}
    return registry.read(
        url, parse=parse, headers=headers, validate=validate, reuse=reuse,
        request=lambda conditional: request("GET", url, {**headers, **conditional}),
    )


def scan_tags(registry, request, repository, rules):
    url = f"{REGISTRY_URL}/v2/{repository}/tags/list?n={TAG_PAGE_SIZE}"
    paths = set()
    tags = {}
    cached = False
    try:
        for _ in range(settings.REGISTRY_MAX_PAGES):
            cursor = httpx.URL(url).params.get("last")
            if cursor in paths:
                raise SourceError("pagination", "Docker Hub Tag 分页重复，未完成本次检查。")
            paths.add(cursor)
            page, from_cache = tag_page(registry, request, url, repository)
            cached = cached or from_cache
            tags.update(dict.fromkeys(page["tags"]))
            url = page["next"]
            if not url:
                break
        else:
            raise SourceError("pagination", "Docker Hub Tag 分页达到检查上限，未完成本次检查。")
    except SourceError as error:
        error.preview = {"mode": "new", "received": len(tags), "cached": cached, "complete": False}
        raise

    include, exclude = rules.get("include", ""), rules.get("exclude", "")
    records = [
        record(repository, tag, tag)
        for tag in tags
        if (not include or fnmatchcase(tag, include)) and not (exclude and fnmatchcase(tag, exclude))
    ]
    excluded = {"name_filter": len(tags) - len(records)} if len(records) != len(tags) else {}
    return scan_result("new", records, len(tags), excluded, cached)
