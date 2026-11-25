import signal
import time

import httpx
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from ...executor import ExecutorLockError, executor_lock, run_cycle
from ...sources import SourceClient


def _stop_worker(signum, frame):
    raise KeyboardInterrupt


class Command(BaseCommand):
    help = "Run the single executor for monitoring checks, connection tests and Webhook deliveries."
    requires_migrations_checks = True

    def handle(self, *args, **options):
        try:
            with (
                executor_lock(),
                httpx.Client(timeout=settings.GITHUB_TIMEOUT, follow_redirects=False) as source_http,
                httpx.Client(timeout=settings.WEBHOOK_TIMEOUT, follow_redirects=False) as webhook_http,
            ):
                collector = SourceClient(source_http)
                self.stdout.write("Release Sentinel worker started.")
                previous_handler = signal.signal(signal.SIGTERM, _stop_worker)
                try:
                    while True:
                        run_cycle(collector, webhook_http)
                        time.sleep(settings.WORKER_POLL_INTERVAL)
                except KeyboardInterrupt:
                    self.stdout.write("Release Sentinel worker stopped.")
                finally:
                    signal.signal(signal.SIGTERM, previous_handler)
        except ExecutorLockError as error:
            raise CommandError(str(error)) from None
