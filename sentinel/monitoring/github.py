import time
from datetime import datetime, timedelta
from functools import partial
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

    def scan(self, task, detection, *, http=None):
        http = self.client if http is None else http
        self._check_rate_limit(skipped=True)
        token, identity = _credentials(task)
        owner = quote(task.owner, safe="")
        repo = quote(task.repo, safe="")
        root = f"https://{API_HOST}/repos/{owner}/{repo}"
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
        for page_number in range(1, settings.GITHUB_MAX_PAGES + 1):
            if url in visited_urls:
                raise GitHubError("pagination", "GitHub list scan incomplete: repeated page URL")
            visited_urls.add(url)
            try:
                page, url = self._fetch(httpx.URL(url), kind, token, identity, http)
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
                return records
        raise GitHubError("pagination", f"GitHub list scan incomplete: more than {settings.GITHUB_MAX_PAGES} pages")

    def _fetch(self, url, kind, token, identity, http):
        paginated = kind != Detection.Kind.COMMIT
        cache_identity = [str(url), ACCEPT, API_VERSION, identity]
        if kind == Detection.Kind.RELEASE:
            cache_identity.append("release-notes-v1")
        return fetch_cached(
            url, cache_key(cache_identity),
            request=partial(self._request, http, url, token),
            parse=partial(_parse_payload, kind),
            source="GitHub",
            now=self.now,
            next_page=_response_next if paginated else None,
            validate_next=_next_page_url if paginated else None,
            page_size=PAGE_SIZE,
        )

    def _check_rate_limit(self, *, skipped=False):
        blocked_until = rate_limit_until()
        if blocked_until and blocked_until > self.now():
            raise GitHubError("rate_limit", "GitHub requests are deferred by a rate limit", blocked_until, skipped=skipped)

    def _request(self, http, url, token, conditional):
        self._check_rate_limit()
        if self.last_started is not None:
            wait = settings.GITHUB_MIN_REQUEST_INTERVAL - (self.monotonic() - self.last_started)
            if wait > 0:
                self.sleep(wait)
        headers = {"User-Agent": USER_AGENT, "Accept": ACCEPT, "X-GitHub-Api-Version": API_VERSION, **conditional}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.last_started = self.monotonic()
        try:
            response = http.get(url, headers=headers, timeout=settings.GITHUB_TIMEOUT, follow_redirects=False)
        except httpx.ProxyError:
            raise GitHubError("proxy", PROXY_CONNECTION_ERROR) from None
        except httpx.TimeoutException as exc:
            raise GitHubError("network", "GitHub request timed out") from exc
        except httpx.RequestError as exc:
            raise GitHubError("network", "GitHub connection failed") from exc
        self._check_status(response)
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
