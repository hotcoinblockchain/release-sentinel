import re
from urllib.parse import unquote, urlsplit

import httpx


GITLAB_COM_API = "https://gitlab.com/api/v4"
GITHUB_RELEASE_DEFAULT_SCAN_PAGES = 3
GITHUB_RELEASE_MAX_SCAN_PAGES = 10
_GITHUB_RELEASE_PREVIOUS_MAX_SCAN_PAGES = 100


def github_release_scan_pages(rules, *, allow_legacy=False):
    if not isinstance(rules, dict):
        raise ValueError("GitHub Release 规则必须为对象。")
    pages = rules.get("scan_pages", GITHUB_RELEASE_DEFAULT_SCAN_PAGES)
    maximum = _GITHUB_RELEASE_PREVIOUS_MAX_SCAN_PAGES if allow_legacy else GITHUB_RELEASE_MAX_SCAN_PAGES
    if type(pages) is not int or not 1 <= pages <= maximum:
        raise ValueError(f"GitHub Release 的扫描页数须为 1 至 {GITHUB_RELEASE_MAX_SCAN_PAGES} 的整数。")
    return min(pages, GITHUB_RELEASE_MAX_SCAN_PAGES)


def normalize_web_url(value):
    if not isinstance(value, str):
        raise ValueError("请输入有效的 HTTP 或 HTTPS URL。")
    value = value.strip()
    try:
        parsed = urlsplit(value)
        port = parsed.port
        url = httpx.URL(value)
    except (ValueError, httpx.InvalidURL):
        raise ValueError("请输入有效的 HTTP 或 HTTPS URL。") from None
    if (
        parsed.scheme not in ("http", "https") or not url.host or "@" in parsed.netloc
        or port == 0 or parsed.netloc.endswith(":") or "\\" in value
        or any(char.isspace() or not char.isprintable() for char in value)
    ):
        raise ValueError("请输入不含用户名或密码的 HTTP 或 HTTPS URL。")
    return str(url.copy_with(fragment=None))


def normalize_gitlab_api_url(value):
    value = value.strip()
    try:
        parsed = urlsplit(value)
        port = parsed.port
        url = httpx.URL(value)
    except (ValueError, httpx.InvalidURL):
        raise ValueError("请输入有效的 GitLab HTTPS 实例或 API 地址。") from None
    if (
        parsed.scheme != "https" or not url.host or "@" in parsed.netloc
        or port == 0 or parsed.netloc.endswith(":")
        or any(char in value for char in ("?", "#", "\\"))
        or any(char.isspace() or ord(char) < 32 for char in value)
    ):
        raise ValueError("请输入不含账号、查询参数或锚点的 GitLab HTTPS 地址。")
    prefix = parsed.path.rstrip("/").removeprefix("/")
    for segment in prefix.split("/") if prefix else ():
        decoded = unquote(segment)
        if not decoded or decoded in (".", "..") or "/" in decoded or "\\" in decoded:
            raise ValueError("GitLab 实例的路径前缀无效。")
    base = str(url).rstrip("/")
    return base if base.endswith("/api/v4") else f"{base}/api/v4"


def normalize_gitlab_project(value):
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        if project_id := value.lstrip("0"):
            return project_id
    else:
        parts = value.split("/")
        if len(parts) > 1 and all(
            part not in (".", "..") and re.fullmatch(r"[A-Za-z0-9_.-]+", part)
            for part in parts
        ):
            return value
    raise ValueError("请输入正整数项目 ID 或 group/subgroup/project 形式的完整项目路径。")
