import logging
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from django.http import HttpResponse
from django.template import Context, Template
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.utils import timezone

from sentinel.presentation_time import SystemTimeFormatter, SystemTimeZoneMiddleware, local_timestamp


@override_settings(TIME_ZONE="UTC", SYSTEM_TIME_ZONE=ZoneInfo("America/New_York"))
class SystemTimePresentationTests(SimpleTestCase):
    def test_template_uses_system_zone_even_with_utc_django_default(self):
        template = Template('{{ moment|date:"Y-m-d H:i O" }}')
        moment = datetime(2026, 11, 25, 15, 54, tzinfo=UTC)

        def render_page(request):
            return HttpResponse(template.render(Context({"moment": moment})))

        with timezone.override(UTC):
            response = SystemTimeZoneMiddleware(render_page)(RequestFactory().get("/"))
            self.assertEqual(response.content.decode(), "2026-11-25 10:54 -0500")
            self.assertEqual(timezone.get_current_timezone(), UTC)

    def test_log_and_embedded_timestamps_respect_historical_dst_offsets(self):
        formatter = SystemTimeFormatter("%(asctime)s %(message)s")
        record = logging.LogRecord("sentinel.test", logging.INFO, "test", 1, "entry", (), None)
        for month, expected in ((1, "10:54:00.000-05:00"), (7, "11:54:00.000-04:00")):
            with self.subTest(month=month):
                moment = datetime(2026, month, 25, 15, 54, tzinfo=UTC)
                record.created = moment.timestamp()
                self.assertEqual(formatter.format(record), f"2026-{month:02d}-25 {expected} entry")
                self.assertEqual(
                    local_timestamp(moment.isoformat()).isoformat(timespec="milliseconds"),
                    f"2026-{month:02d}-25T{expected}",
                )
