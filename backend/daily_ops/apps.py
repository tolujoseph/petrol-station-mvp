from django.apps import AppConfig


class DailyOpsConfig(AppConfig):
    name = 'daily_ops'

    def ready(self):
        from . import access_signals, security_signals  # noqa: F401
