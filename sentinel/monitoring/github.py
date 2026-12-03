import time
from datetime import datetime
from fnmatch import fnmatchcase
from functools import partial
from threading import Lock
from urllib.parse import quote

import httpx
from django.conf import settings
from django.utils import timezone

from .credentials import credential_environment_name
from .github_rate_limits import (
    UNRESOLVED_AUTH,
    anonymous_scope,
    github_response_limit,
    github_token,
    graphql_scope,
    known_token_scope,
    remember_token_scope,
    request_rate_deferral,
    token_fingerprint,
)
from .http_cache import cache_key, fetch_cached
from .http_utils import date_field as _date
from .http_utils import object_payload as _object
from .http_utils import release_notes_excerpt
from .http_utils import text_field as _text
from .models import CredentialReference, Detection
from .release_notes_source import (
    attach_summary_inputs, capture_options, fetch_with_release_notes, process_release_notes, summary_detail_body,
)
from .source_config import github_release_scan_pages
from .source_errors import SourceError as GitHubError
from .source_http import PROXY_AUTHENTICATION_ERROR, PROXY_CONNECTION_ERROR


API_HOST = "api.github.com"
API_VERSION = "2026-03-10"
ACCEPT = "application/vnd.github+json"
USER_AGENT = "release-sentinel/0.1"
PAGE_SIZE = 100
GRAPHQL_RELEASES = """
query RepositoryReleases($owner: String!, $repo: String!, $first: Int!, $after: String) {
  repository(owner: $owner, name: $repo) {
    releases(first: $first, after: $after, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { databaseId tagName name url isDraft isPrerelease isLatest publishedAt description }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


def _credentials(task):
    token = github_token(task)
    credential = {"kind": CredentialReference.Kind.TOKEN, "purpose": "GitHub token"}
    reference = task.token_credential
    name = (
        ["managed", reference.pk] if reference is not None and reference.encrypted_data
        else credential_environment_name(reference, task.token_env, **credential)
    )
    identity = cache_key([name, token, task.auth_scope])
    quota_key = token_fingerprint(token) if token else anonymous_scope(task)
    return token, identity, quota_key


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


def _graphql_release_record(raw):
    latest = raw.get("isLatest")
    if type(latest) is not bool:
        raise ValueError("Invalid latest release marker")
    record = _release_record({
        "id": raw.get("databaseId"), "tag_name": raw.get("tagName"), "name": raw.get("name"), "html_url": raw.get("url"),
        "draft": raw.get("isDraft"), "prerelease": raw.get("isPrerelease"),
        "published_at": raw.get("publishedAt"), "body": raw.get("description"),
    }, cached=False)
    if latest and (record["draft"] or record["prerelease"]):
        raise ValueError("Latest must be a published full release")
    return {**record, "is_latest": latest}


def _graphql_payload(response):
    if response.status_code != 200:
        return {}, []
    try:
        payload = _object(response.json())
        errors = payload.get("errors", [])
        if not isinstance(errors, list):
            raise ValueError("Invalid GraphQL errors")
        return payload, [_object(error) for error in errors]
    except (ValueError, OverflowError) as exc:
        raise GitHubError("parse", "GitHub GraphQL response does not match the expected format") from exc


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
        self._request_lock = Lock()

    def scan(self, task, detection, *, http=None, capture_release_summary=False, select_initial_release=False):
        http = self.client if http is None else http
        token, identity, quota_key = _credentials(task)
        root = self._repository_url(task)
        kind = detection.kind
        if kind == Detection.Kind.COMMIT:
            ref = quote(f"heads/{detection.rules['branch']}", safe="")
            payload, _ = self._fetch(httpx.URL(f"{root}/commits/{ref}"), kind, token, identity, quota_key, http)
            return payload

        releases = kind == Detection.Kind.RELEASE
        graphql = releases and bool(token)
        identifier = "id" if releases else "name"
        notes_options = capture_options(
            task, detection, capture_release_summary=capture_release_summary, select_initial_release=select_initial_release,
        )
        try:
            max_pages = (
                github_release_scan_pages(detection.rules, allow_legacy=True) if releases else settings.GITHUB_MAX_PAGES
            )
        except ValueError as exc:
            raise GitHubError("configuration", str(exc)) from None
        if graphql:
            fetch = partial(self._fetch_graphql_releases, task, token, quota_key, http, **notes_options)
            next_page = None
        else:
            endpoint = "releases" if releases else "tags"
            fetch = partial(self._fetch, kind=kind, token=token, identity=identity, quota_key=quota_key,
                            http=http, **notes_options)
            next_page = f"{root}/{endpoint}?per_page={PAGE_SIZE}"
        visited = set()
        seen = set()
        records = []
        for page_number in range(1, max_pages + 1):
            if next_page in visited:
                pointer = "cursor" if graphql else "URL"
                raise GitHubError("pagination", f"GitHub list scan incomplete: repeated page {pointer}")
            visited.add(next_page)
            try:
                page, next_page = fetch(next_page)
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
            if not next_page:
                break
        if next_page and not releases:
            raise GitHubError("pagination", f"GitHub list scan incomplete: more than {max_pages} pages")
        if releases and select_initial_release and task.notify_on_first_check and not detection.first_check_completed:
            initial_release_id = self._initial_release_id(
                root, detection.rules, records, token, identity, quota_key, http, truncated=bool(next_page),
            )
            return ReleaseScan(records, initial_release_id=initial_release_id)
        return records

    def _initial_release_id(self, root, rules, records, token, identity, quota_key, http, *, truncated):
        eligible = [record for record in records if github_release_matches(record, rules)]
        if not eligible or rules.get("include_prereleases"):
            return newest_github_release_id(eligible)
        if token:
            latest_id = next((record["id"] for record in eligible if record["is_latest"]), None)
            return latest_id if latest_id is not None else newest_github_release_id(eligible)

        url = httpx.URL(f"{root}/releases/latest")
        key = cache_key([str(url), ACCEPT, API_VERSION, identity])
        latest, _ = fetch_cached(
            url, key,
            request=partial(self._request, http, url, token, quota_key, operation="release_latest"),
            parse=_parse_latest,
            source="GitHub Latest Release",
            now=self.now,
        )
        corresponding = next((record for record in records if record["id"] == latest["id"]), None)
        if corresponding is None and truncated:
            return newest_github_release_id(eligible)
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
        token, identity, quota_key = _credentials(task)
        url = httpx.URL(f"{self._repository_url(task)}/releases/{release_id}")
        key = cache_key([str(url), ACCEPT, API_VERSION, identity, "release-summary-body-v1", max_chars])
        result, _ = fetch_cached(
            url, key,
            request=partial(
                self._request, self.client if http is None else http, url, token, quota_key,
                deadline=deadline, operation="release_detail",
            ),
            parse=partial(summary_detail_body, release_id=release_id, max_chars=max_chars, id_field="id", body_field="body"),
            source="GitHub release details",
            now=self.now,
        )
        return result["body"], result["input_truncated"]

    def _fetch(self, url, kind, token, identity, quota_key, http, **notes_options):
        url = httpx.URL(url)
        paginated = kind != Detection.Kind.COMMIT
        cache_identity = [str(url), ACCEPT, API_VERSION, identity]
        if kind == Detection.Kind.RELEASE:
            cache_identity.append("release-notes-v1")
        return fetch_with_release_notes(
            url, cache_identity,
            request=partial(self._request, http, url, token, quota_key, operation=str(kind)),
            parse=partial(_parse_payload, kind),
            body_field="body",
            source="GitHub",
            now=self.now,
            next_page=_response_next if paginated else None,
            validate_next=_next_page_url if paginated else None,
            page_size=PAGE_SIZE,
            **notes_options,
        )

    def _fetch_graphql_releases(self, task, token, quota_key, http, cursor, **notes_options):
        url = httpx.URL(f"https://{API_HOST}/graphql")
        request_body = {
            "query": GRAPHQL_RELEASES,
            "variables": {"owner": task.owner, "repo": task.repo, "first": PAGE_SIZE, "after": cursor},
        }
        payload = self._request(http, url, token, quota_key, {}, operation="release_graphql", graphql=request_body)
        try:
            repository = _object(_object(payload.get("data")).get("repository"))
            releases = _object(repository.get("releases"))
            nodes = releases.get("nodes")
            if not isinstance(nodes, list) or len(nodes) > PAGE_SIZE:
                raise ValueError("Invalid GraphQL release nodes")
            page = _object(releases.get("pageInfo"))
            has_next_page = page.get("hasNextPage")
            next_cursor = page.get("endCursor")
            if type(has_next_page) is not bool or (has_next_page and (
                not nodes or not isinstance(next_cursor, str) or not next_cursor
            )):
                raise ValueError("Invalid GraphQL pagination")
            records = [_graphql_release_record(_object(node)) for node in nodes]
            summary_inputs = process_release_notes(nodes, records, body_field="description", **notes_options)
        except (ValueError, OverflowError) as exc:
            raise GitHubError("parse", "GitHub GraphQL response does not match the expected format") from exc
        attach_summary_inputs(records, summary_inputs)
        return records, next_cursor if has_next_page else None

    def _request(self, http, url, token, quota_key, conditional, *, operation, deadline=None, graphql=None):
        if deadline is None:
            self._request_lock.acquire()
        else:
            remaining = deadline - self.monotonic()
            if remaining <= 0 or not self._request_lock.acquire(timeout=remaining):
                raise GitHubError("network", "GitHub release details request timed out")
        try:
            known_scope = known_token_scope(quota_key) if token else quota_key
            scope = known_scope or UNRESOLVED_AUTH
            active_scope = graphql_scope(scope) if graphql is not None else scope
            if delay := request_rate_deferral(active_scope, self.now()):
                raise delay
            if known_scope is None:
                if graphql is not None and (delay := request_rate_deferral(scope, self.now())):
                    raise delay
                scope = self._identify_account(http, token, quota_key, deadline)
                active_scope = graphql_scope(scope) if graphql is not None else scope
                if delay := request_rate_deferral(active_scope, self.now()):
                    raise delay
            response = self._send(http, url, token, conditional, deadline, graphql=graphql)
            if graphql is None:
                self._check_status(response, active_scope, operation, conditional=bool(conditional))
                result = response
            else:
                result, errors = _graphql_payload(response)
                self._check_status(response, active_scope, operation, graphql_errors=errors)
                if errors:
                    types = [error.get("type") for error in errors]
                    if any(kind in ("FORBIDDEN", "UNAUTHORIZED") for kind in types):
                        raise GitHubError("authorization", "GitHub GraphQL authentication or permissions rejected")
                    if "NOT_FOUND" in types:
                        raise GitHubError("resource", "GitHub GraphQL repository unavailable")
                    raise GitHubError("upstream", "GitHub GraphQL release query returned errors")
                if response.status_code != 200:
                    raise GitHubError("request", f"Unexpected GitHub GraphQL response (HTTP {response.status_code})")
            if deadline is not None and self.monotonic() >= deadline:
                raise GitHubError("network", "GitHub release details request timed out")
            return result
        finally:
            self._request_lock.release()

    def _identify_account(self, http, token, fingerprint, deadline):
        response = self._send(http, httpx.URL(f"https://{API_HOST}/user"), token, {}, deadline)
        account_id = None
        if response.status_code == 200:
            try:
                account_id = _object(response.json()).get("id")
            except ValueError:
                pass
        valid_id = type(account_id) is int and 0 < account_id < 2**63
        scope = remember_token_scope(fingerprint, account_id) if valid_id else UNRESOLVED_AUTH
        unsupported = (
            response.status_code == 403 and "resource not accessible by integration" in response.text[:4096].lower()
        )
        self._check_status(response, scope, "account", allow_inaccessible_profile=unsupported)
        if unsupported:
            return remember_token_scope(fingerprint, None)
        if not valid_id:
            raise GitHubError("parse", "GitHub account response lacks a valid account ID")
        return scope

    def _send(self, http, url, token, conditional, deadline, *, graphql=None):
        headers = {"User-Agent": USER_AGENT, "Accept": ACCEPT, "X-GitHub-Api-Version": API_VERSION, **conditional}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        now = self.monotonic()
        wait = 0 if self.last_started is None else max(0, self.last_started + settings.GITHUB_MIN_REQUEST_INTERVAL - now)
        if deadline is not None and now + wait >= deadline:
            raise GitHubError("network", "GitHub release details request timed out")
        if wait:
            self.sleep(wait)
        timeout = settings.GITHUB_TIMEOUT
        if deadline is not None:
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                raise GitHubError("network", "GitHub release details request timed out")
            timeout = min(timeout, remaining)
        self.last_started = self.monotonic()
        try:
            if graphql is not None:
                return http.post(url, json=graphql, headers=headers, timeout=timeout, follow_redirects=False)
            return http.get(url, headers=headers, timeout=timeout, follow_redirects=False)
        except httpx.ProxyError:
            raise GitHubError("proxy", PROXY_CONNECTION_ERROR) from None
        except httpx.TimeoutException as exc:
            raise GitHubError("network", "GitHub request timed out") from exc
        except httpx.RequestError as exc:
            raise GitHubError("network", "GitHub connection failed") from exc

    def _check_status(
        self, response, scope, operation, *, conditional=False, allow_inaccessible_profile=False, graphql_errors=(),
    ):
        status = response.status_code
        if status == 407:
            raise GitHubError("proxy", PROXY_AUTHENTICATION_ERROR)
        if delay := github_response_limit(
            response, scope, now=self.now(), operation=operation, conditional=conditional, graphql_errors=graphql_errors,
        ):
            raise delay
        if status in (200, 304) or allow_inaccessible_profile:
            return
        if status in (401, 403):
            raise GitHubError("authorization", f"GitHub authentication or permissions rejected (HTTP {status})")
        if status in (404, 409, 410) or 300 <= status < 400:
            raise GitHubError("resource", f"GitHub resource unavailable or moved (HTTP {status})")
        if 500 <= status < 600:
            raise GitHubError("upstream", f"GitHub service error (HTTP {status})")
        raise GitHubError("request", f"Unexpected GitHub response (HTTP {status})")
