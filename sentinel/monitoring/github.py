import time
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from functools import partial
from threading import Lock
from urllib.parse import quote

import httpx
from django.conf import settings
from django.utils import timezone

from .credentials import credential_environment_name, resolve_environment
from .http_cache import cache_key, fetch_cached
from .http_utils import date_field as _date
from .http_utils import object_payload as _object
from .http_utils import release_notes_excerpt, retry_after_at, unix_timestamp
from .http_utils import text_field as _text
from .models import CredentialReference, Detection, GitHubThrottle
from .source_errors import SourceError as GitHubError
from .source_http import PROXY_AUTHENTICATION_ERROR, PROXY_CONNECTION_ERROR


API_HOST = "api.github.com"
API_VERSION = "2026-03-10"
ACCEPT = "application/vnd.github+json"
USER_AGENT = "release-sentinel/0.1"
PAGE_SIZE = 100


def rate_limit_until() -> datetime | None:
    return GitHubThrottle.objects.filter(pk=1).values_list("next_allowed_at", flat=True).first()


def _credentials(task):
    credential = {"kind": CredentialReference.Kind.TOKEN, "purpose": "GitHub token"}
    reference = task.token_credential
    token = resolve_environment(reference, task.token_env, required=reference is not None, **credential)
    if not token.isascii() or any(not 33 <= ord(character) <= 126 for character in token):
        raise GitHubError("configuration", "GitHub token has an invalid value")
    name = (
        ["managed", reference.pk] if reference is not None and reference.encrypted_data
        else credential_environment_name(reference, task.token_env, **credential)
    )
    identity = cache_key([name, token, task.auth_scope])
    return token, identity


def _commit_record(record, cached):
    details = record if cached else _object(record.get("commit", {}))
    upstream_at = details.get("upstream_at")
    if not cached:
        upstream_at = _object(details.get("committer", {})).get("date")
    return {
        "sha": _text(record.get("sha"), required=True),
        "message": _text(details.get("message")),
        "url": _text(record.get("url" if cached else "html_url")),
        "upstream_at": _date(upstream_at),
    }


def _release_record(record, cached):
    release_id = record.get("id")
    draft = record.get("draft")
    prerelease = record.get("prerelease")
    if type(release_id) is not int or release_id <= 0:
        raise ValueError("Invalid release identifier")
    if type(draft) is not bool or type(prerelease) is not bool:
        raise ValueError("Invalid release state")
    return {
        "id": release_id,
        "tag": _text(record.get("tag" if cached else "tag_name"), required=True),
        "title": _text(record.get("title" if cached else "name")),
        "url": _text(record.get("url" if cached else "html_url")),
        "draft": draft,
        "prerelease": prerelease,
        "upstream_at": _date(record.get("upstream_at" if cached else "published_at")),
        "release_notes": release_notes_excerpt(record.get("release_notes" if cached else "body")),
    }


class ReleaseScan(list):
    def __init__(self, records, *, initial_release_id):
        super().__init__(records)
        self.initial_release_id = initial_release_id


def github_release_matches(record, rules):
    if record["draft"] or (record["prerelease"] and not rules.get("include_prereleases")):
        return False
    include, exclude = rules.get("include", ""), rules.get("exclude", "")
    tag = record["tag"]
    return (not include or fnmatchcase(tag, include)) and not (exclude and fnmatchcase(tag, exclude))


def newest_github_release_id(records):
    return max(
        ((datetime.fromisoformat(record["upstream_at"]), record["id"]) for record in records if record["upstream_at"]),
        default=(None, None),
    )[1]


def _parse_latest(payload, *, cached):
    release = _release_record(_object(payload), cached)
    if release["draft"] or release["prerelease"]:
        raise ValueError("Latest must be a published full release")
    return release


def _summary_body(value, max_chars):
    if value is None:
        return "", False
    if not isinstance(value, str):
        raise ValueError("Invalid release body")
    body = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    bounded = body[:max_chars].encode("utf-8", errors="replace").decode("utf-8")
    return bounded, len(body) > max_chars


def _release_detail_body(payload, *, cached, release_id, max_chars):
    record = _object(payload)
    if cached:
        if not isinstance(record.get("body"), str) or type(record.get("input_truncated")) is not bool:
            raise ValueError("Invalid cached release body")
        if len(record["body"]) > max_chars:
            raise ValueError("Cached release body exceeds its limit")
        return record
    if type(record.get("id")) is not int or record["id"] != release_id or "body" not in record:
        raise ValueError("Invalid release detail")
    body, truncated = _summary_body(record["body"], max_chars)
    return {"body": body, "input_truncated": truncated}


def _tag_record(record, cached):
    details = record if cached else _object(record.get("commit"))
    return {"name": _text(record.get("name"), required=True), "sha": _text(details.get("sha"), required=True)}


def _parse_payload(kind, payload, *, cached=False):
    if kind == Detection.Kind.COMMIT:
        return _commit_record(_object(payload), cached)
    if not isinstance(payload, list):
        raise ValueError("Expected a list")
    normalise = _release_record if kind == Detection.Kind.RELEASE else _tag_record
    return [normalise(_object(record), cached) for record in payload]


def _next_page_url(current, target):
    if not target:
        return ""
    try:
        following = current.join(target)
    except (httpx.InvalidURL, TypeError, ValueError) as exc:
        raise GitHubError("pagination", "Invalid GitHub pagination link") from exc
    if (
        following.scheme != "https"
        or following.host != API_HOST
        or following.port is not None
        or following.userinfo
        or following.fragment
    ):
        raise GitHubError("pagination", "GitHub pagination link has an unexpected origin")

    current_parts = current.path.lower().split("/")
    next_parts = following.path.lower().split("/")
    # GitHub may replace /repos/OWNER/REPO with /repositories/ID in Link.
    numeric_repo = (
        current_parts[1] == "repos"
        and len(next_parts) == 4
        and next_parts[1] == "repositories"
        and next_parts[2].isascii()
        and next_parts[2].isdigit()
        and next_parts[3] == current_parts[-1]
    )
    if next_parts != current_parts and not numeric_repo:
        raise GitHubError("pagination", "GitHub pagination link has an unexpected endpoint")
    return str(following)


def _response_next(response, url, _payload):
    if "link" not in response.headers:
        return None
    links = response.links
    if response.headers["link"] and (
        not links or any(not link.get("url") or not link.get("rel") for link in links.values())
    ):
        raise GitHubError("pagination", "Invalid GitHub pagination Link header")
    return _next_page_url(url, links.get("next", {}).get("url"))


class GitHubClient:
    def __init__(self, client, *, now=timezone.now, sleep=time.sleep, monotonic=time.monotonic):
        self.client = client
        self.now = now
        self.sleep = sleep
        self.monotonic = monotonic
        self.last_started = None
        self._request_start_lock = Lock()

    def scan(self, task, detection, *, http=None, capture_release_summary=False, select_initial_release=False):
        http = self.client if http is None else http
        self._check_rate_limit(skipped=True)
        token, identity = _credentials(task)
        root = self._repository_url(task)
        kind = detection.kind
        if kind == Detection.Kind.COMMIT:
            ref = quote(f"heads/{detection.rules['branch']}", safe="")
            payload, _ = self._fetch(httpx.URL(f"{root}/commits/{ref}"), kind, token, identity, http)
            return payload

        endpoint = "releases" if kind == Detection.Kind.RELEASE else "tags"
        identifier = "id" if kind == Detection.Kind.RELEASE else "name"
        url = f"{root}/{endpoint}?per_page={PAGE_SIZE}"
        visited_urls = set()
        seen = set()
        records = []
        select_initial_release = (
            kind == Detection.Kind.RELEASE and select_initial_release
            and task.notify_on_first_check and not detection.first_check_completed
        )
        max_chars = None
        if (
            kind == Detection.Kind.RELEASE and capture_release_summary
            and (detection.initialized_at is not None or select_initial_release)
            and task.release_summary_enabled and task.release_summary_provider_id is not None
        ):
            max_chars = task.release_summary_provider.max_input_chars
        for page_number in range(1, settings.GITHUB_MAX_PAGES + 1):
            if url in visited_urls:
                raise GitHubError("pagination", "GitHub list scan incomplete: repeated page URL")
            visited_urls.add(url)
            try:
                page, url = self._fetch(httpx.URL(url), kind, token, identity, http, max_chars=max_chars)
            except GitHubError as exc:
                raise GitHubError(
                    exc.category,
                    f"GitHub list scan incomplete on page {page_number}: {exc}",
                    exc.retry_at,
                    skipped=exc.skipped,
                ) from exc
            for record in page:
                key = record[identifier]
                if key in seen:
                    raise GitHubError("pagination", "GitHub list scan incomplete: duplicate record across the scan")
                seen.add(key)
                records.append(record)
            if not url:
                if select_initial_release:
                    initial_release_id = self._initial_release_id(root, detection.rules, records, token, identity, http)
                    return ReleaseScan(records, initial_release_id=initial_release_id)
                return records
        raise GitHubError("pagination", f"GitHub list scan incomplete: more than {settings.GITHUB_MAX_PAGES} pages")

    def _initial_release_id(self, root, rules, records, token, identity, http):
        eligible = [record for record in records if github_release_matches(record, rules)]
        if not eligible or rules.get("include_prereleases"):
            return newest_github_release_id(eligible)

        url = httpx.URL(f"{root}/releases/latest")
        key = cache_key([str(url), ACCEPT, API_VERSION, identity])
        latest, _ = fetch_cached(
            url, key,
            request=partial(self._request, http, url, token),
            parse=_parse_latest,
            source="GitHub Latest Release",
            now=self.now,
        )
        corresponding = next((record for record in records if record["id"] == latest["id"]), None)
        if corresponding is None or any(
            corresponding[field] != latest[field] for field in ("tag", "draft", "prerelease", "upstream_at")
        ):
            raise GitHubError("pagination", "GitHub list scan incomplete: Latest release differs from the list")
        if github_release_matches(corresponding, rules):
            return corresponding["id"]
        return newest_github_release_id(eligible)

    @staticmethod
    def _repository_url(task):
        owner = quote(task.owner, safe="")
        repo = quote(task.repo, safe="")
        return f"https://{API_HOST}/repos/{owner}/{repo}"

    def release_summary_body(self, task, release_id, *, max_chars, timeout_seconds=None, http=None):
        if type(release_id) is not int or release_id <= 0:
            raise GitHubError("configuration", "GitHub release identifier is invalid")
        deadline = self.monotonic() + timeout_seconds if timeout_seconds is not None else None
        self._check_rate_limit(skipped=True)
        token, identity = _credentials(task)
        url = httpx.URL(f"{self._repository_url(task)}/releases/{release_id}")
        key = cache_key([str(url), ACCEPT, API_VERSION, identity, "release-summary-body-v1", max_chars])
        result, _ = fetch_cached(
            url, key,
            request=partial(self._request, self.client if http is None else http, url, token, deadline=deadline),
            parse=partial(_release_detail_body, release_id=release_id, max_chars=max_chars),
            source="GitHub release details",
            now=self.now,
        )
        return result["body"], result["input_truncated"]

    def _fetch(self, url, kind, token, identity, http, *, max_chars=None):
        paginated = kind != Detection.Kind.COMMIT
        cache_identity = [str(url), ACCEPT, API_VERSION, identity]
        if kind == Detection.Kind.RELEASE:
            cache_identity.append("release-notes-v1")
        summary_inputs = {}

        def parse(payload, *, cached):
            parsed = _parse_payload(kind, payload, cached=cached)
            if max_chars is not None and not cached:
                for raw, record in zip(payload, parsed):
                    value = raw.get("body")
                    if "body" in raw and not record["draft"] and (isinstance(value, str) or value is None):
                        summary_inputs[record["id"]] = _summary_body(value, max_chars)
            return parsed

        payload, next_url = fetch_cached(
            url, cache_key(cache_identity),
            request=partial(self._request, http, url, token),
            parse=parse,
            source="GitHub",
            now=self.now,
            next_page=_response_next if paginated else None,
            validate_next=_next_page_url if paginated else None,
            page_size=PAGE_SIZE,
        )
        # Keep the conditional list cache in its existing excerpt-only format.
        if summary_inputs:
            for record in payload:
                if record["id"] in summary_inputs:
                    record["_summary_body"], record["_summary_body_truncated"] = summary_inputs[record["id"]]
        return payload, next_url

    def _check_rate_limit(self, *, skipped=False):
        blocked_until = rate_limit_until()
        if blocked_until and blocked_until > self.now():
            raise GitHubError("rate_limit", "GitHub requests are deferred by a rate limit", blocked_until, skipped=skipped)

    def _request(self, http, url, token, conditional, *, deadline=None):
        self._check_rate_limit()
        headers = {"User-Agent": USER_AGENT, "Accept": ACCEPT, "X-GitHub-Api-Version": API_VERSION, **conditional}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        # Coordinate request starts with the executor's background release-detail lookup.
        with self._request_start_lock:
            now = self.monotonic()
            wait = 0 if self.last_started is None else max(0, self.last_started + settings.GITHUB_MIN_REQUEST_INTERVAL - now)
            if deadline is not None and now + wait >= deadline:
                raise GitHubError("network", "GitHub release details request timed out")
            if wait:
                self.sleep(wait)
            self.last_started = self.monotonic()
        timeout = settings.GITHUB_TIMEOUT
        if deadline is not None:
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                raise GitHubError("network", "GitHub release details request timed out")
            timeout = min(timeout, remaining)
        try:
            response = http.get(url, headers=headers, timeout=timeout, follow_redirects=False)
        except httpx.ProxyError:
            raise GitHubError("proxy", PROXY_CONNECTION_ERROR) from None
        except httpx.TimeoutException as exc:
            raise GitHubError("network", "GitHub request timed out") from exc
        except httpx.RequestError as exc:
            raise GitHubError("network", "GitHub connection failed") from exc
        self._check_status(response)
        if deadline is not None and self.monotonic() >= deadline:
            raise GitHubError("network", "GitHub release details request timed out")
        return response

    def _check_status(self, response):
        status = response.status_code
        if status == 407:
            raise GitHubError("proxy", PROXY_AUTHENTICATION_ERROR)
        remaining = response.headers.get("x-ratelimit-remaining")
        retry_after = response.headers.get("retry-after")
        limited = status == 429 or (
            status == 403
            and (
                remaining == "0"
                or retry_after is not None
                or any(marker in response.text.lower() for marker in ("rate limit", "abuse detection"))
            )
        )
        if limited or (status in (200, 304) and remaining == "0"):
            now = self.now()
            reset_at = unix_timestamp(response.headers.get("x-ratelimit-reset")) if remaining == "0" else None
            retry_at = max(
                (value for value in (retry_after_at(retry_after, now), reset_at) if value and value > now),
                default=now + timedelta(minutes=1),
            )
            GitHubThrottle.objects.update_or_create(pk=1, defaults={"next_allowed_at": retry_at})
            if limited:
                raise GitHubError("rate_limit", f"GitHub rate limited the request (HTTP {status})", retry_at)
        if status in (200, 304):
            return
        if status in (401, 403):
            raise GitHubError("authorization", f"GitHub authentication or permissions rejected (HTTP {status})")
        if status in (404, 409, 410) or 300 <= status < 400:
            raise GitHubError("resource", f"GitHub resource unavailable or moved (HTTP {status})")
        if 500 <= status < 600:
            raise GitHubError("upstream", f"GitHub service error (HTTP {status})")
        raise GitHubError("request", f"Unexpected GitHub response (HTTP {status})")
