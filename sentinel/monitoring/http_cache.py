import hashlib
import json

from .models import RequestCache
from .source_errors import SourceError


def cache_key(parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def conditional_headers(cached):
    if cached and cached.etag:
        return {"If-None-Match": cached.etag}
    if cached and cached.last_modified:
        return {"If-Modified-Since": cached.last_modified}
    return {}


def store_cached_result(key, headers, payload, next_url=""):
    RequestCache.objects.update_or_create(
        key=key,
        defaults={
            "etag": headers.get("etag", ""),
            "last_modified": headers.get("last-modified", ""),
            "payload": payload,
            "next_url": next_url,
        },
    )


def refresh_cached_validators(cached, headers, now, next_url=""):
    fields = {
        "etag": headers.get("etag", cached.etag),
        "last_modified": headers.get("last-modified", cached.last_modified),
        "next_url": next_url,
    }
    if any(getattr(cached, field) != value for field, value in fields.items()):
        RequestCache.objects.filter(pk=cached.pk).update(**fields, updated_at=now())


def fetch_cached(
    url, key, *, request, parse, source, now, next_page=None, validate_next=None, page_size=None,
):
    cached = RequestCache.objects.filter(key=key).first()
    conditional = conditional_headers(cached)

    response = request(conditional)
    if response.status_code == 304:
        if conditional:
            reused = _reuse(cached, response, url, parse, now, next_page, validate_next, page_size)
            if reused is not None:
                return reused
        response = request({})
        if response.status_code == 304:
            raise SourceError("cache", f"{source} returned 304 without a usable cached response")

    try:
        payload = parse(response.json(), cached=False)
    except (ValueError, OverflowError) as exc:
        raise SourceError("parse", f"{source} response does not match the expected format") from exc
    next_url = (next_page(response, url, payload) or "") if next_page else ""
    store_cached_result(key, response.headers, payload, next_url)
    return payload, next_url


def _reuse(cached, response, url, parse, now, next_page, validate_next, page_size):
    try:
        payload = parse(cached.payload, cached=True)
        next_url = validate_next(url, cached.next_url) if validate_next else ""
    except (ValueError, SourceError, OverflowError):
        return None

    provided_next = next_page(response, url, payload) if next_page else ""
    # A cached full last page can gain a successor even if its body is unchanged.
    if next_page and provided_next is None and not next_url and len(payload) == page_size:
        return None
    if provided_next is not None:
        next_url = provided_next
    refresh_cached_validators(cached, response.headers, now, next_url)
    return payload, next_url
