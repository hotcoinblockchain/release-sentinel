from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from django.utils import timezone as django_timezone
from django.utils.dateparse import parse_datetime


RELEASE_NOTES_LIMIT = 256


def object_payload(value):
    if not isinstance(value, dict):
        raise ValueError("Expected an object")
    return value


def text_field(value, *, required=False):
    if not required and value is None:
        return ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError("Invalid text field")
    return value


def release_notes_excerpt(value):
    if not isinstance(value, str):
        return ""
    notes = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(notes) > RELEASE_NOTES_LIMIT:
        notes = f"{notes[:RELEASE_NOTES_LIMIT]}…"
    # JSON can contain escaped lone surrogates, which the card cannot send as UTF-8.
    return notes.encode("utf-8", errors="replace").decode("utf-8")


def date_field(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Invalid upstream timestamp")
    parsed = parse_datetime(value)
    if parsed is None or django_timezone.is_naive(parsed):
        raise ValueError("Invalid upstream timestamp")
    return parsed.isoformat()


def unix_timestamp(value):
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def retry_after_at(value: str | None, now: datetime) -> datetime | None:
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        try:
            return now + timedelta(seconds=int(value))
        except (ValueError, OverflowError):
            return None
    try:
        parsed = parsedate_to_datetime(value)
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed
