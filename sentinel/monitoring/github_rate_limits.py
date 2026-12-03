import logging
from collections import defaultdict
from datetime import timedelta
from hashlib import sha256

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .credentials import resolve_environment
from .http_utils import retry_after_at, unix_timestamp
from .models import CredentialReference, Detection, GitHubRateLimit, GitHubThrottle, GitHubTokenAccount, MonitorTask
from .source_errors import SourceError


logger = logging.getLogger(__name__)
SECONDARY = "secondary:github"
LEGACY = "legacy:github"
UNRESOLVED_AUTH = "unresolved-auth"


def github_token(task):
    reference = task.token_credential
    token = resolve_environment(
        reference, task.token_env, kind=CredentialReference.Kind.TOKEN, purpose="GitHub token",
        required=reference is not None,
    )
    if not token.isascii() or any(not 33 <= ord(character) <= 126 for character in token):
        raise SourceError("configuration", "GitHub token has an invalid value")
    return token


def token_fingerprint(token):
    return sha256(token.encode("ascii")).hexdigest()


def anonymous_scope(task):
    route = f"proxy:{task.proxy.alias}" if task.proxy_id else "direct"
    ip = settings.GITHUB_ANONYMOUS_EGRESS_IPS.get(route)
    return f"anonymous:{ip or 'unknown'}"


def _account_scope(account_id):
    return UNRESOLVED_AUTH if account_id is None else f"account:{account_id}"


def graphql_scope(primary_scope):
    return f"graphql:{primary_scope}"


def known_token_scope(fingerprint):
    rows = GitHubTokenAccount.objects.filter(pk=fingerprint).values_list("account_id", flat=True)
    return next((_account_scope(account_id) for account_id in rows), None)


def remember_token_scope(fingerprint, account_id):
    GitHubTokenAccount.objects.update_or_create(pk=fingerprint, defaults={"account_id": account_id})
    return _account_scope(account_id)


def _active_limits(now, scopes=None):
    limits = GitHubRateLimit.objects.filter(next_allowed_at__gt=now)
    if scopes is not None:
        limits = limits.filter(pk__in=(*scopes, SECONDARY))
    result = dict(limits.values_list("pk", "next_allowed_at"))
    legacy = GitHubThrottle.objects.filter(pk=1, next_allowed_at__gt=now).values_list("next_allowed_at", flat=True).first()
    if legacy is not None:
        result[LEGACY] = legacy
    return result


def _delay(scope, retry_at):
    reason = {
        LEGACY: "GitHub 仍在升级前记录的限流等待期。",
        SECONDARY: "GitHub 次级限流，暂缓请求。",
    }.get(scope, "GitHub 主要额度限流，等待额度重置。")
    return SourceError("rate_limit", reason, retry_at, skipped=True)


def _deferral(limits, primary_scope):
    latest = max(
        ((limits[scope], scope) for scope in (LEGACY, SECONDARY, primary_scope) if scope in limits),
        default=None,
    )
    return _delay(latest[1], latest[0]) if latest else None


def request_rate_deferral(primary_scope, now):
    return _deferral(_active_limits(now, (primary_scope,)), primary_scope)


def github_rate_deferrals(tasks, now=None, *, rest_only=False):
    limits = _active_limits(now if now is not None else timezone.now())
    if not limits:
        return {}

    affected = {}
    authenticated = {}
    for task in tasks:
        if task.source != MonitorTask.Source.GITHUB:
            continue
        try:
            token = github_token(task)
        except SourceError:
            delay = _deferral(limits, None)
        else:
            if token:
                authenticated[task.pk] = token_fingerprint(token)
                continue
            delay = _deferral(limits, anonymous_scope(task))
        if delay is not None:
            affected[task.pk] = delay

    if authenticated:
        accounts = dict(GitHubTokenAccount.objects.filter(pk__in=set(authenticated.values())).values_list("pk", "account_id"))
        active = defaultdict(set)
        if not rest_only:
            for task_id, kind in Detection.objects.filter(
                task_id__in=authenticated, enabled=True,
            ).values_list("task_id", "kind"):
                active[task_id].add(kind)
        for task_id, fingerprint in authenticated.items():
            scope = _account_scope(accounts.get(fingerprint))
            kinds = active[task_id]
            scopes = []
            if Detection.Kind.RELEASE in kinds:
                scopes.append(graphql_scope(scope))
            if kinds != {Detection.Kind.RELEASE} or fingerprint not in accounts:
                scopes.append(scope)
            delays = (_deferral(limits, required_scope) for required_scope in scopes)
            delay = max((value for value in delays if value is not None), key=lambda value: value.retry_at, default=None)
            if delay is not None:
                affected[task_id] = delay
    return affected


def github_rate_deferral(task, now=None):
    return github_rate_deferrals((task,), now).get(task.pk)


def _header_count(value):
    if value and len(value) <= 10 and value.isascii() and value.isdecimal():
        return int(value)
    return None


def _record_cooldown(scope, now, requested_until=None):
    with transaction.atomic():
        previous = GitHubRateLimit.objects.select_for_update().filter(pk=scope).first()
        failures = 0
        if scope == SECONDARY:
            failures = min(6, previous.consecutive_failures + 1) if previous else 1
        if requested_until is None:
            seconds = 60 * 2 ** (failures - 1) if scope == SECONDARY else 60
            requested_until = now + timedelta(seconds=seconds)
        if previous:
            requested_until = max(requested_until, previous.next_allowed_at)
        GitHubRateLimit.objects.update_or_create(pk=scope, defaults={
            "next_allowed_at": requested_until, "consecutive_failures": failures,
        })
    return requested_until


def github_response_limit(response, primary_scope, *, now, operation, conditional, graphql_errors=()):
    status = response.status_code
    headers = response.headers
    remaining = _header_count(headers.get("X-RateLimit-Remaining"))
    reset = unix_timestamp(headers.get("X-RateLimit-Reset"))
    retry_header = headers.get("Retry-After")
    retry = retry_after_at(retry_header, now)
    message = response.text[:4096].lower() if status in (403, 429) else " ".join(
        value[:4096].lower() for error in graphql_errors if isinstance(value := error.get("message"), str)
    )
    secondary_reported = any(marker in message for marker in ("secondary rate limit", "abuse detection"))
    graphql_limited = bool(graphql_errors) and (
        remaining == 0 or retry is not None or "rate limit" in message or secondary_reported
        or any(error.get("type") == "RATE_LIMITED" for error in graphql_errors)
    )
    limited = status == 429 or (
        status == 403 and (remaining == 0 or retry is not None or "rate limit" in message or secondary_reported)
    ) or graphql_limited
    primary = remaining == 0 and (limited or status in (200, 304))
    secondary = limited and (not primary or secondary_reported)
    waits = {}
    if primary:
        until = max((value for value in (reset, retry) if value and value > now), default=None)
        waits[primary_scope] = _record_cooldown(primary_scope, now, until)
    if secondary:
        waits[SECONDARY] = _record_cooldown(SECONDARY, now, retry if retry and retry > now else None)
    elif status in (200, 304) and GitHubRateLimit.objects.filter(pk=SECONDARY, next_allowed_at__lte=now).exists():
        GitHubRateLimit.objects.filter(pk=SECONDARY, next_allowed_at__lte=now).delete()

    resource = headers.get("X-RateLimit-Resource")
    retry_value = _header_count(retry_header)
    logger.log(
        logging.WARNING if waits else logging.INFO,
        "GitHub API operation=%s scope=%s status=%s conditional=%s X-RateLimit-Limit=%s "
        "X-RateLimit-Remaining=%s X-RateLimit-Reset=%s Retry-After=%s resource=%s primary_wait=%s secondary_wait=%s",
        operation, primary_scope, status, conditional, _header_count(headers.get("X-RateLimit-Limit")), remaining,
        int(reset.timestamp()) if reset else None,
        retry_value if retry_value is not None else (retry.isoformat() if retry else None),
        resource if resource in ("core", "search", "graphql") else None,
        waits.get(primary_scope), waits.get(SECONDARY),
    )
    if limited:
        return _deferral(waits, primary_scope)
    return None
