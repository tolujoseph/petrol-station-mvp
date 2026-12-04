"""Export expired online audit events for protected retention."""
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.core.serializers.json import DjangoJSONEncoder
from django.utils import timezone

from daily_ops.models import SecurityEvent
from daily_ops.services.security_audit import emit


class Command(BaseCommand):
    help = 'Write audit events older than the configured online retention window as JSON Lines.'

    def handle(self, *args, **options):
        cutoff = timezone.now() - timedelta(days=settings.SECURITY_AUDIT_RETENTION_DAYS)
        rows = SecurityEvent.objects.filter(recorded_at__lt=cutoff).order_by('recorded_at', 'id')
        emit('security_audit.archive_started', 'started', metadata={'cutoff': cutoff.isoformat()})
        encoder = DjangoJSONEncoder()
        count = 0
        for event in rows.values().iterator(chunk_size=1000):
            self.stdout.write(encoder.encode(event))
            count += 1
        emit('security_audit.archive_finished', 'success',
             metadata={'cutoff': cutoff.isoformat(), 'row_count': count})
