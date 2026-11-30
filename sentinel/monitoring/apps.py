from django.apps import AppConfig


class MonitoringConfig(AppConfig):
    name = "sentinel.monitoring"
    verbose_name = "版本监控"

    def ready(self):
        from . import queue_signals  # noqa: F401
