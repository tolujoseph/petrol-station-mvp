"""Preview or activate a station's verified opening boundary and pilot restrictions."""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.http import Http404

from daily_ops.api.business_dates import query_date
from daily_ops.models import Station, User
from daily_ops.services.access import lock_station_for_actor
from daily_ops.services.month_closure import ClosedAccountingMonth
from daily_ops.services.start_date import NotReady, check_start, start
from rest_framework.exceptions import ValidationError


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument('--station', type=int, required=True)
        parser.add_argument('--owner', type=int, required=True)
        parser.add_argument('--date', required=True)
        parser.add_argument('--apply', action='store_true')

    def handle(self, *, station, owner, date, apply, **options):
        try:
            day = query_date(date)
        except ValidationError as exc:
            raise CommandError('Use an explicit cutover trading date.') from exc
        site = Station.objects.filter(pk=station).first()
        actor = User.objects.filter(pk=owner).first()
        if not site or not actor:
            raise CommandError('Use an existing station and authorized owner.')
        try:
            with transaction.atomic():
                site = lock_station_for_actor(site, actor, owner_only=True)
                if site.operational_cutover == day:
                    self.stdout.write(f'Station {station} already uses cutover {day}.')
                    return
                check_start(site, day)
                if apply:
                    start(site, day)
        except NotReady as exc:
            raise CommandError(str(exc)) from exc
        except Http404 as exc:
            raise CommandError('Use an authorized station owner.') from exc
        except ClosedAccountingMonth as exc:
            raise CommandError('The date affects a closed accounting month.') from exc
        self.stdout.write(f'{"Activated" if apply else "Ready for"} station {station} cutover on {day}.')
