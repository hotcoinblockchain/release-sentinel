from fnmatch import fnmatchcase
from html.parser import HTMLParser
from posixpath import normpath
from time import monotonic
from urllib.parse import unquote, urlsplit

import httpx
import regex
from django.conf import settings
from packaging.version import InvalidVersion, Version

from .source_errors import SourceError


MAX_PATTERN_LENGTH = 1024
MAX_VERSION_LENGTH = 256
MAX_LINK_LENGTH = 4096
SAMPLE_LIMIT = 8


def _compile_rules(kind, rules):
    if kind not in ("web", "directory") or not isinstance(rules, dict):
        raise ValueError("网页版本检测配置无效。")
    pattern = rules.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip() or len(pattern) > MAX_PATTERN_LENGTH:
        raise ValueError(f"请输入长度不超过 {MAX_PATTERN_LENGTH} 的版本提取正则。")
    strategy = rules.get("strategy", "all" if kind == "directory" else "single")
    if strategy not in ("single", "max", "all"):
        raise ValueError("结果策略请选择 single、max 或 all。")
    if not isinstance(rules.get("strip_v", False), bool):
        raise ValueError("版本前缀规范化选项无效。")
    filters = ["include", "exclude"]
    if kind == "directory":
        if rules.get("entry_type", "any") not in ("any", "file", "directory"):
            raise ValueError("目录条目类型请选择任意、文件或目录。")
        filters.extend(("entry_include", "entry_exclude"))
    if any(not isinstance(rules.get(key, ""), str) for key in filters):
        raise ValueError("包含和排除规则必须为 glob 文本。")
    try:
        compiled = regex.compile(pattern, regex.VERSION0)
    except (regex.error, ValueError, OverflowError, RecursionError, MemoryError):
        raise ValueError("版本提取正则无效或过于复杂。") from None
    if "version" not in compiled.groupindex:
        raise ValueError("版本提取正则必须包含命名捕获组 (?P<version>...)。")
    return compiled, strategy


def validate_version_rules(kind, rules):
    _compile_rules(kind, rules)


def _included(value, include, exclude):
    return (not include or fnmatchcase(value, include)) and not (exclude and fnmatchcase(value, exclude))


def _resolve_link(base, value):
    if not value or not (value := value.strip()) or any(ord(char) < 32 or char == "\\" for char in value):
        return None
    try:
        link = base.join(value)
    except (ValueError, httpx.InvalidURL):
        return None
    if link.scheme not in ("http", "https") or not link.host or link.userinfo:
        return None
    return link


def _is_parent_or_self(path, source_path):
    target = normpath(unquote(path or "/")).rstrip("/")
    return target == source_path or source_path.startswith(target + "/")


def _directory_entry(base, source_path, href):
    if href.lstrip().startswith(("#", "?")) or not (link := _resolve_link(base, href)):
        return None
    path = urlsplit(str(link)).path
    if (link.scheme, link.host, link.port) == (base.scheme, base.host, base.port):
        if _is_parent_or_self(path, source_path):
            return None
    encoded_name = path.rstrip("/").rsplit("/", 1)[-1]
    try:
        name = unquote(encoded_name, errors="strict")
    except UnicodeDecodeError:
        return None
    if not name or name in (".", "..") or "/" in name or "\\" in name or not name.isprintable():
        return None
    return name, str(link.copy_with(fragment=None)), "directory" if path.endswith("/") else "file"


class _DirectoryLinks(HTMLParser):
    def __init__(self, on_href, check_budget):
        super().__init__()
        self.on_href = on_href
        self.check_budget = check_budget

    def handle_starttag(self, tag, attrs):
        self.check_budget()
        if tag == "a":
            for name, value in attrs:
                if name == "href" and value:
                    self.on_href(value)
                    break


def extract_versions(text, final_url, kind, rules):
    deadline = monotonic() + settings.WEB_REGEX_TIMEOUT
    preview = {
        "request_ok": True, "final_url": final_url, "matches": 0, "valid": 0, "eligible": 0, "merged": 0,
        "samples": [], "samples_truncated": False, "versions": [], "strategy": "",
    }
    groups = {}

    def fail(category, message):
        raise SourceError(category, message, preview=preview)

    def remaining():
        seconds = deadline - monotonic()
        if seconds <= 0:
            fail("timeout", "网页版本提取超过总时间预算。")
        return seconds

    try:
        pattern, strategy = _compile_rules(kind, rules)
    except ValueError as exc:
        fail("configuration", str(exc))
    preview["strategy"] = strategy
    base = httpx.URL(final_url)
    bound = settings.WEB_MAX_CANDIDATES
    matched_url = kind == "web" and "url" in pattern.groupindex

    def record_matches(subject, entry_url=None, entry_eligible=True):
        try:
            matches = pattern.finditer(subject, timeout=remaining())
            for match in matches:
                remaining()
                preview["matches"] += 1
                if preview["matches"] > settings.WEB_MAX_MATCHES:
                    fail("limit", "版本正则匹配数量超过上限。")
                raw = match.group("version")
                if raw is None:
                    continue
                if len(raw) > MAX_VERSION_LENGTH:
                    fail("limit", "版本捕获长度超过上限。")
                version = raw.strip()
                if rules.get("strip_v") and version[:1] in ("v", "V"):
                    version = version[1:].strip()
                if not version or not version.isprintable():
                    continue
                preview["valid"] += 1
                if preview["valid"] > bound:
                    fail("limit", "有效版本候选数量超过上限。")
                link = _resolve_link(base, match.group("url")) if matched_url else None
                url = entry_url or (str(link) if link else final_url)
                if len(url) > MAX_LINK_LENGTH:
                    fail("limit", "版本链接长度超过上限。")
                if len(preview["samples"]) < SAMPLE_LIMIT:
                    preview["samples"].append({"raw": raw, "version": version, "url": url})
                else:
                    preview["samples_truncated"] = True
                if not entry_eligible or not _included(version, rules.get("include", ""), rules.get("exclude", "")):
                    continue
                preview["eligible"] += 1
                originals, links = groups.setdefault(version, (set(), set()))
                originals.add(raw)
                links.add(url)
                preview["merged"] = len(groups)
        except TimeoutError:
            fail("timeout", "版本正则匹配超时。")
        except (RecursionError, MemoryError, regex.error):
            fail("limit", "版本正则匹配超过可处理范围。")

    if kind == "directory":
        source_path = normpath(unquote(urlsplit(final_url).path or "/")).rstrip("/")
        entry_type = rules.get("entry_type", "any")
        entry_count = 0

        def on_href(href):
            nonlocal entry_count
            if not (entry := _directory_entry(base, source_path, href)):
                return
            entry_count += 1
            if entry_count > bound:
                fail("limit", "下载目录链接候选数量超过上限。")
            name, url, link_type = entry
            selected = (entry_type in ("any", link_type)) and _included(
                name, rules.get("entry_include", ""), rules.get("entry_exclude", ""),
            )
            record_matches(name, url, selected)

        parser = _DirectoryLinks(on_href, remaining)
        try:
            parser.feed(text)
            parser.close()
        except (AssertionError, ValueError):
            fail("parse", "下载目录 HTML 无法解析。")
    else:
        record_matches(text)

    remaining()
    if not preview["matches"]:
        fail("parse", "版本正则未匹配到内容。")
    if not preview["valid"]:
        fail("parse", "正则匹配后没有有效的版本捕获。")
    if not groups:
        preview["reason"] = "无符合条件版本。"
    elif strategy == "single" and len(groups) != 1:
        fail("ambiguity", "single 策略需要唯一版本，归并后仍有多个版本。")
    elif strategy == "max":
        try:
            comparable = []
            for identity in groups:
                remaining()
                comparable.append((Version(identity), identity))
        except InvalidVersion:
            fail("parse", "max 策略存在无法按 PEP 440 比较的版本。")
        best = max(value for value, _ in comparable)
        selected = [identity for value, identity in comparable if value == best]
        if len(selected) != 1:
            fail("ambiguity", "max 策略的最高比较值相同，但版本身份不同。")
        groups = {selected[0]: groups[selected[0]]}
    versions = [
        {"version": identity, "raw_versions": sorted(originals), "links": sorted(links)}
        for identity, (originals, links) in sorted(groups.items())
    ]
    remaining()
    preview["versions"] = versions
    return preview
