import os
from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.http import Http404

from daily_ops.models import HistoricalAttemptEvent, Station, User
from daily_ops.services.access import lock_station_for_actor
from daily_ops.services.historical_import import audit_event


class Command(BaseCommand):
    help = 'Close a pending historical attempt after confirming its process terminated.'

    def add_arguments(self, parser):
        parser.add_argument('--operator', type=int, required=True)
        parser.add_argument('--station', type=int, required=True)
        parser.add_argument('--confirm-terminated', action='store_true', required=True)
        parser.add_argument('attempt', type=UUID)

    @transaction.atomic
    def handle(self, *args, **options):
        db = connection.settings_dict
        if (not settings.DEBUG or connection.vendor != 'postgresql'
                or os.environ.get('DATABASE_URL') or not db['HOST'].startswith('/')
                or db['NAME'] != os.environ.get('HISTORICAL_LOCAL_DATABASE')):
            raise CommandError('Historical recovery requires the selected local PostgreSQL review database.')
        station = Station.objects.filter(pk=options['station']).first()
        actor = User.objects.filter(pk=options['operator']).first()
        try:
            if station is None or actor is None:
                raise Http404
            lock_station_for_actor(station, actor, owner_only=True)
        except Http404 as exc:
            raise CommandError('Operator is not authorized for this station.') from exc
        events = HistoricalAttemptEvent.objects.filter(attempt=options['attempt'], station_id=station.pk)
        started = events.filter(outcome='started').first()
        if not started or events.exclude(outcome='started').exists():
            raise CommandError('No pending attempt at this station.')
        audit_event(started.attempt, station.pk, actor.pk, started.source_digest, started.plan_digest,
                    'abandoned', failure_category='confirmed_process_termination')
        self.stdout.write(str(started.attempt))
