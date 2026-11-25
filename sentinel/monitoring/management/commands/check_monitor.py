import httpx
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from ...checking import check_task
from ...executor import ExecutorLockError, executor_lock
from ...models import MonitorTask
from ...sources import SourceClient


class Command(BaseCommand):
    help = "Check one enabled monitor task synchronously."
    requires_migrations_checks = True

    def add_arguments(self, parser):
        parser.add_argument("--task-id", required=True, type=int)

    def handle(self, *args, task_id, **options):
        try:
            with executor_lock():
                task = MonitorTask.objects.filter(pk=task_id).only("enabled").first()
                if task is None:
                    raise CommandError(f"Monitor task {task_id} does not exist.")
                if not task.enabled:
                    raise CommandError(f"Monitor task {task_id} is paused.")
                with httpx.Client(timeout=settings.GITHUB_TIMEOUT, follow_redirects=False) as client:
                    check_task(task_id, SourceClient(client))
        except ExecutorLockError as error:
            raise CommandError(str(error)) from None
