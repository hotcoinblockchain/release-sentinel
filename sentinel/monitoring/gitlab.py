import time
from datetime import timedelta
from functools import partial
from urllib.parse import quote, unquote

import httpx
from django.conf import settings
from django.utils import timezone

from .credentials import credential_environment_name, resolve_environment
from .http_cache import cache_key, fetch_cached
from .http_utils import date_field, object_payload, release_notes_excerpt, retry_after_at, text_field, unix_timestamp
from .models import CredentialReference, Detection, GitLabThrottle
from .release_notes_source import capture_options, fetch_with_release_notes, summary_detail_body
from .source_config import normalize_gitlab_api_url, normalize_gitlab_project
from .source_errors import SourceError
from .source_http import PROXY_AUTHENTICATION_ERROR, PROXY_CONNECTION_ERROR


ACCEPT = "application/json"
USER_AGENT = "release-sentinel/0.1"
PAGE_SIZE = 100


def _credentials(task):
    credential = {"kind": CredentialReference.Kind.TOKEN, "purpose": "GitLab token"}
    reference = task.token_credential
    token = resolve_environment(reference, task.token_env, required=reference is not None, **credential)
    if not token.isascii() or any(not 33 <= ord(character) <= 126 for character in token):
        raise SourceError("configuration", "GitLab token has an invalid value")
    name = (
        ["managed", reference.pk] if reference is not None and reference.encrypted_data
        else credential_environment_name(reference, task.token_env, **credential)
    )
    return token, cache_key([name, token, task.auth_scope])


def _commit_record(record, cached):
    if cached:
        commit = record
        upstream_at = commit.get("upstream_at")
    else:
        commit = object_payload(record.get("commit"))
        upstream_at = commit.get("committed_date") or commit.get("created_at")
    return {
        "sha": text_field(commit.get("sha" if cached else "id"), required=True),
        "message": text_field(commit.get("message")),
        "url": text_field(commit.get("url" if cached else "web_url")),
        "upstream_at": date_field(upstream_at),
    }


def _release_record(record, cached):
    tag = text_field(record.get("tag" if cached else "tag_name"), required=True)
    published = date_field(record.get("upstream_at" if cached else "released_at"))
    if published is None:
        raise ValueError("Missing release timestamp")
    url = record.get("url") if cached else object_payload(record.get("_links") or {}).get("self")
    return {
        "id": tag,
        "tag": tag,
        "title": text_field(record.get("title" if cached else "name")),
        "url": text_field(url),
        "upstream_at": published,
        "release_notes": release_notes_excerpt(record.get("release_notes" if cached else "description")),
    }


def _tag_record(record, cached):
    sha = record.get("sha") if cached else object_payload(record.get("commit")).get("id")
    return {
        "name": text_field(record.get("name"), required=True),
        "sha": text_field(sha, required=True),
        "raw_oid": text_field(record.get("raw_oid" if cached else "target"), required=True),
        "upstream_at": date_field(record.get("upstream_at" if cached else "created_at")),
        "url": text_field(record.get("url")),
    }


def _parse_payload(kind, payload, *, cached):
    if kind == Detection.Kind.COMMIT:
        return _commit_record(object_payload(payload), cached)
    if not isinstance(payload, list):
        raise ValueError("Expected a list")
    parse_record = _release_record if kind == Detection.Kind.RELEASE else _tag_record
    return [parse_record(object_payload(record), cached) for record in payload]


def _page_number(value):
    if not value or not value.isascii() or not value.isdecimal() or len(value) > 10:
        raise SourceError("pagination", "Invalid GitLab pagination page number")
    return int(value)


def _validate_next(current, target):
    if not target:
        return ""
    try:
        following = current.join(target)
    except (httpx.InvalidURL, TypeError, ValueError) as exc:
        raise SourceError("pagination", "Invalid GitLab pagination link") from exc
    if (
        (following.scheme, following.host, following.port) != (current.scheme, current.host, current.port)
        or following.userinfo
        or following.fragment
        or following.path != current.path
    ):
        raise SourceError("pagination", "GitLab pagination link has an unexpected origin or endpoint")
    parameters = following.params.multi_items()
    if current.path.endswith("/releases"):
        project = current.raw_path.partition(b"?")[0].split(b"/")[-2].decode("ascii")
        defaults = {"id": unquote(project), "order_by": "released_at", "sort": "desc"}
        # GitLab echoes the project and default sort in Release pagination links.
        parameters = [(name, value) for name, value in parameters if defaults.get(name) != value]
    if (
        _page_number(following.params.get("page")) != _page_number(current.params.get("page", "1")) + 1
        or following.params.get("per_page") != current.params.get("per_page")
        or len(parameters) != 2
    ):
        raise SourceError("pagination", "GitLab pagination link does not advance to the next page")
    return str(current.copy_with(params=parameters))


def _response_next(response, url, payload):
    current = _page_number(url.params.get("page", "1"))
    headers = response.headers
    if "x-page" in headers and _page_number(headers["x-page"]) != current:
        raise SourceError("pagination", "GitLab response reports an unexpected page number")

    next_link = None
    if "link" in headers:
        links = response.links
        if headers["link"] and (
            not links or any(not link.get("url") or not link.get("rel") for link in links.values())
        ):
            raise SourceError("pagination", "Invalid GitLab pagination Link header")
        next_link = _validate_next(url, links.get("next", {}).get("url"))

    next_number = None
    if "x-next-page" in headers:
        next_number = _page_number(headers["x-next-page"]) if headers["x-next-page"] else 0
        if next_number not in (0, current + 1) or (next_link is not None and bool(next_link) != bool(next_number)):
            raise SourceError("pagination", "GitLab response reports an inconsistent next page")
    if "x-total-pages" in headers:
        total = _page_number(headers["x-total-pages"])
        more = total > current
        if (next_link is not None and bool(next_link) != more) or (
            next_number is not None and bool(next_number) != more
        ):
            raise SourceError("pagination", "GitLab response reports inconsistent pagination totals")
        next_number = current + 1 if more else 0

    if next_link is not None:
        return next_link
    if next_number is not None:
        return str(url.copy_set_param("page", next_number)) if next_number else ""
    # Probe the next offset when the server omits all next-page metadata on a full 200 page.
    if response.status_code == 200 and len(payload) == PAGE_SIZE:
        return str(url.copy_set_param("page", current + 1))
    return None


class GitLabClient:
    def __init__(self, client, *, now=timezone.now, monotonic=time.monotonic):
        self.client = client
        self.now = now
        self.monotonic = monotonic

    @staticmethod
    def _project_url(task):
        try:
            instance = normalize_gitlab_api_url(task.gitlab_api_url)
            project = normalize_gitlab_project(task.gitlab_project)
        except ValueError as exc:
            raise SourceError("configuration", "GitLab API address or project identifier is invalid") from exc
        return instance, f"{instance}/projects/{quote(project, safe='')}"

    def scan(self, task, detection, *, capture_release_summary=False, select_initial_release=False):
        instance, root = self._project_url(task)
        self._check_rate_limit(instance, skipped=True)
        token, identity = _credentials(task)
        kind = detection.kind
        if kind == Detection.Kind.COMMIT:
            branch = detection.rules.get("branch")
            if not isinstance(branch, str) or not branch.strip():
                raise SourceError("configuration", "GitLab Commit requires a branch")
            url = httpx.URL(f"{root}/repository/branches/{quote(branch, safe='')}")
            return self._fetch(url, kind, token, identity, instance)[0]

        endpoint = "releases" if kind == Detection.Kind.RELEASE else "repository/tags"
        identifier = "id" if kind == Detection.Kind.RELEASE else "name"
        url = f"{root}/{endpoint}?per_page={PAGE_SIZE}"
        records = {}
        max_pages = settings.GITLAB_MAX_PAGES
        notes_options = capture_options(
            task, detection, capture_release_summary=capture_release_summary, select_initial_release=select_initial_release,
        )
        for page_number in range(1, max_pages + 1):
            try:
                page, url = self._fetch(httpx.URL(url), kind, token, identity, instance, **notes_options)
            except SourceError as exc:
                raise SourceError(
                    exc.category, f"GitLab list scan incomplete on page {page_number}: {exc}", exc.retry_at,
                    skipped=exc.skipped,
                ) from exc
            for record in page:
                key = record[identifier]
                if key in records:
                    raise SourceError("pagination", "GitLab list scan incomplete: duplicate record across the scan")
                records[key] = record
            if not url:
                return list(records.values())
        raise SourceError("pagination", f"GitLab list scan incomplete: more than {max_pages} pages")

    def release_summary_body(self, task, release_id, *, max_chars, timeout_seconds=None):
        if not isinstance(release_id, str) or not release_id.strip() or release_id in (".", ".."):
            raise SourceError("configuration", "GitLab release tag is invalid")
        try:
            tag = quote(release_id, safe="")
        except UnicodeEncodeError:
            raise SourceError("configuration", "GitLab release tag is invalid") from None
        deadline = self.monotonic() + timeout_seconds if timeout_seconds is not None else None
        instance, root = self._project_url(task)
        self._check_rate_limit(instance, skipped=True)
        token, identity = _credentials(task)
        url = httpx.URL(f"{root}/releases/{tag}")
        key = cache_key(["gitlab-v4", str(url), ACCEPT, identity, "release-summary-body-v1", max_chars])
        result, _ = fetch_cached(
            url, key,
            request=partial(self._request, url, token, instance, deadline=deadline),
            parse=partial(
                summary_detail_body, release_id=release_id, max_chars=max_chars,
                id_field="tag_name", body_field="description",
            ),
            source="GitLab release details",
            now=self.now,
        )
        return result["body"], result["input_truncated"]

    def _fetch(self, url, kind, token, identity, instance, **notes_options):
        paginated = kind != Detection.Kind.COMMIT
        cache_identity = ["gitlab-v4", str(url), ACCEPT, identity]
        if kind == Detection.Kind.RELEASE:
            cache_identity.append("release-notes-v1")
        return fetch_with_release_notes(
            url, cache_identity,
            request=partial(self._request, url, token, instance),
            parse=partial(_parse_payload, kind),
            body_field="description",
            source="GitLab",
            now=self.now,
            next_page=_response_next if paginated else None,
            validate_next=_validate_next if paginated else None,
            page_size=PAGE_SIZE,
            **notes_options,
        )

    def _check_rate_limit(self, instance, *, skipped=False):
        blocked_until = (
            GitLabThrottle.objects.filter(pk=instance).values_list("next_allowed_at", flat=True).first()
        )
        if blocked_until is not None and blocked_until > self.now():
            raise SourceError(
                "rate_limit", "GitLab instance requests are deferred by a rate limit", blocked_until, skipped=skipped,
            )

    def _request(self, url, token, instance, conditional, *, deadline=None):
        self._check_rate_limit(instance)
        headers = {"User-Agent": USER_AGENT, "Accept": ACCEPT, **conditional}
        if token:
            headers["PRIVATE-TOKEN"] = token
        timeout = settings.GITLAB_TIMEOUT
        if deadline is not None:
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                raise SourceError("network", "GitLab release details request timed out")
            timeout = min(timeout, remaining)
        try:
            response = self.client.get(url, headers=headers, timeout=timeout, follow_redirects=False)
        except httpx.ProxyError:
            raise SourceError("proxy", PROXY_CONNECTION_ERROR) from None
        except httpx.TimeoutException as exc:
            raise SourceError("network", "GitLab request timed out") from exc
        except httpx.RequestError as exc:
            raise SourceError("network", "GitLab connection failed") from exc
        self._check_status(response, instance)
        if deadline is not None and self.monotonic() >= deadline:
            raise SourceError("network", "GitLab release details request timed out")
        return response

    def _check_status(self, response, instance):
        status = response.status_code
        if status == 407:
            raise SourceError("proxy", PROXY_AUTHENTICATION_ERROR)
        headers = response.headers
        remaining = headers.get("ratelimit-remaining", headers.get("x-ratelimit-remaining"))
        if status == 429 or (status in (200, 304) and remaining == "0"):
            now = self.now()
            suggested_times = (
                retry_after_at(headers.get("retry-after"), now),
                retry_after_at(headers.get("ratelimit-resettime"), now),
                unix_timestamp(headers.get("ratelimit-reset", headers.get("x-ratelimit-reset"))),
            )
            resume = max((value for value in suggested_times if value and value > now),
                         default=now + timedelta(minutes=1))
            GitLabThrottle.objects.update_or_create(pk=instance, defaults={"next_allowed_at": resume})
            if status == 429:
                raise SourceError("rate_limit", "GitLab rate limited the request (HTTP 429)", resume)
        if status in (200, 304):
            return
        if status in (401, 403):
            raise SourceError("authorization", f"GitLab authentication or permissions rejected (HTTP {status})")
        if status in (404, 410) or 300 <= status < 400:
            raise SourceError("resource", f"GitLab resource unavailable or moved (HTTP {status})")
        if 500 <= status < 600:
            raise SourceError("upstream", f"GitLab service error (HTTP {status})")
        raise SourceError("request", f"Unexpected GitLab response (HTTP {status})")
