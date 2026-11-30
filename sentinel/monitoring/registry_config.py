import re
from urllib.parse import unquote, urlsplit

import httpx
from packaging.utils import InvalidName, canonicalize_name


DEFAULT_NPM_REGISTRY = "https://registry.npmjs.org/"
REGISTRY_SOURCES = frozenset(("docker", "pypi", "npm", "maven"))
REGISTRY_TARGET_FIELDS = (
    "registry_target", "maven_group", "registry_url", "registry_auth", "registry_username", "registry_token_encrypted",
)
_REPOSITORY_PART = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_MAVEN_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]+")
_NPM_COMPONENT = r"[A-Za-z0-9_~-][A-Za-z0-9._~-]*"
_MODES = {"docker": ("new", "digest"), "npm": ("new", "dist_tag"), "pypi": ("new",), "maven": ("new",)}


def normalize_docker_repository(value):
    parts = value.strip().split("/")
    if len(parts) == 1:
        parts.insert(0, "library")
    if (
        len(parts) != 2
        or "." in parts[0]
        or not all(re.fullmatch(_REPOSITORY_PART, part) for part in parts)
        or len("/".join(parts)) > 255
    ):
        raise ValueError("请输入 Docker Hub 镜像名称或 namespace/repository，不含地址、Tag 或摘要。")
    return "/".join(parts)


def normalize_docker_tag(value):
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", value):
        raise ValueError("请输入有效的 Docker Tag，例如 latest。")
    return value


def normalize_docker_username(value):
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value):
        raise ValueError("请输入有效的 Docker Hub 用户名。")
    return value


def normalize_registry_token(value):
    if not re.fullmatch(r"[!-~]{1,4096}", value):
        raise ValueError("访问令牌必填，且不能包含空白或控制字符。")
    return value


def normalize_pypi_name(value):
    try:
        value = canonicalize_name(value.strip(), validate=True)
    except InvalidName:
        raise ValueError("请输入有效的 Python 包名。") from None
    if len(value) > 512:
        raise ValueError("Python 包名过长。")
    return value


def normalize_npm_name(value):
    value = value.strip()
    if len(value) > 214 or not re.fullmatch(rf"(?:@{_NPM_COMPONENT}/)?{_NPM_COMPONENT}", value):
        raise ValueError("请输入有效的 npm 包名，例如 lodash 或 @babel/core。")
    return value


def normalize_npm_registry(value):
    value = value.strip() or DEFAULT_NPM_REGISTRY
    try:
        parsed = urlsplit(value)
        port = parsed.port
        url = httpx.URL(value)
    except (ValueError, httpx.InvalidURL):
        raise ValueError("请输入有效的 npm Registry HTTP 或 HTTPS 地址。") from None
    if (
        parsed.scheme not in ("https", "http") or not url.host or "@" in parsed.netloc
        or port == 0 or parsed.netloc.endswith(":")
        or any(char in value for char in ("?", "#", "\\"))
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError("Registry 地址不能包含用户名、密码、查询参数或锚点。")
    for segment in parsed.path.strip("/").split("/") if parsed.path.strip("/") else ():
        decoded = unquote(segment)
        if not decoded or decoded in (".", "..") or "/" in decoded or "\\" in decoded or "\x00" in decoded:
            raise ValueError("Registry 地址的路径前缀无效。")
    return str(url).rstrip("/") + "/"


def normalize_npm_tag(value):
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_~-][A-Za-z0-9._~-]{0,127}", value):
        raise ValueError("请输入有效的 npm dist-tag，例如 latest、next 或 beta。")
    return value


def normalize_maven_coordinate(group, artifact):
    group, artifact = group.strip(), artifact.strip()
    if len(group) > 512 or not all(_MAVEN_IDENTIFIER.fullmatch(part) for part in group.split(".")):
        raise ValueError("请输入有效的 Maven groupId，例如 org.apache.commons。")
    if len(artifact) > 512 or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", artifact):
        raise ValueError("请输入有效的 Maven artifactId，例如 commons-lang3。")
    return group, artifact


def normalize_registry_rules(source, rules):
    mode = rules.get("mode") or "new"
    if mode not in _MODES.get(source, ()):
        raise ValueError("监控模式与数据源不兼容。")
    if mode != "new":
        normalize = normalize_docker_tag if source == "docker" else normalize_npm_tag
        return {"mode": mode, "tag": normalize(rules.get("tag") or "latest")}

    result = {"mode": mode}
    for key in ("include", "exclude"):
        pattern = rules.get(key, "")
        if not isinstance(pattern, str) or len(pattern) > 255 or "\x00" in pattern:
            raise ValueError("包含／排除规则必须为不超过 255 字符的 glob。")
        result[key] = pattern
    for key, sources in (("include_prereleases", ("pypi", "npm")), ("include_yanked", ("pypi",))):
        if source in sources:
            flag = rules.get(key, False)
            if not isinstance(flag, bool):
                raise ValueError("版本筛选开关无效。")
            result[key] = flag
    return result
