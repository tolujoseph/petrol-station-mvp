from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from daily_ops.models import NotificationOutbox
from daily_ops.services.notification_delivery import deliver_one


class Command(BaseCommand):
    help = 'Retry pending or failed station alert emails; delivery can be repeated after a crash.'

    def add_arguments(self, parser):
        parser.add_argument('--station',type=int,required=True)
        parser.add_argument('--limit',type=int,default=100)

    def handle(self, *args, **options):
        if not settings.DEBUG and settings.MAILERS['default']['BACKEND'] in ('django.core.mail.backends.console.EmailBackend', 'config.mail.UnconfiguredEmailBackend'):
            raise CommandError('Configure a delivery backend before running this worker outside debug mode.')
        ids=list(NotificationOutbox.objects.filter(alert__station_id=options['station'],status__in=['pending','failed']).order_by('id').values_list('id',flat=True)[:max(0,min(options['limit'],1000))])
        counts={}
        for pk in ids:
            state=deliver_one(pk); counts[state]=counts.get(state,0)+1
        self.stdout.write(str(counts))
