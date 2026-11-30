import logging
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from tzlocal import get_localzone


def load_system_timezone():
    try:
        return get_localzone()
    except (OSError, ValueError, ZoneInfoNotFoundError):
        try:
            with Path("/etc/localtime").open("rb") as tzfile:
                return ZoneInfo.from_file(tzfile)
        except (OSError, ValueError):
            return UTC


def local_timestamp(value):
    if isinstance(value, str):
        try:
            moment = parse_datetime(value)
            if moment is not None and timezone.is_aware(moment):
                return timezone.localtime(moment, settings.SYSTEM_TIME_ZONE)
        except (ValueError, OverflowError):
            pass
    return None


class SystemTimeZoneMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        with timezone.override(settings.SYSTEM_TIME_ZONE):
            return self.get_response(request)


class SystemTimeFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        local = datetime.fromtimestamp(record.created, settings.SYSTEM_TIME_ZONE)
        return local.strftime(datefmt) if datefmt else local.isoformat(sep=" ", timespec="milliseconds")
