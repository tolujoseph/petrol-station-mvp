"""Publish the station's active undated financial fields from an explicit cutover date."""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from daily_ops.api.business_dates import query_date
from daily_ops.models import FinancialFieldVersion, Station, User
from daily_ops.services.access import lock_station_for_actor
from daily_ops.services.financial_fields import publish_field_version
from daily_ops.services.month_closure import ClosedAccountingMonth, require_open
from daily_ops.services.stage_deadlines import LAGOS


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument('--station', type=int, required=True)
        parser.add_argument('--owner', type=int, required=True)
        parser.add_argument('--effective-from', required=True, metavar='YYYY-MM-DD')
        parser.add_argument('--reason', required=True)
        parser.add_argument('--apply', action='store_true', help='Publish the listed versions. Default is preview.')

    def handle(self, *, station, owner, effective_from, reason, apply, **options):
        reason = reason.strip()
        if not reason:
            raise CommandError('A cutover reason is required.')
        try:
            day = query_date(effective_from, 'effective_from')
        except ValidationError as exc:
            raise CommandError('Provide a valid cutover trading date.') from exc
        site = Station.objects.filter(pk=station).first()
        actor = User.objects.filter(pk=owner).first()
        if not site or not actor:
            raise CommandError('Use an existing station and authorized owner.')
        try:
            with transaction.atomic():
                lock_station_for_actor(site, actor, owner_only=True)
                pending = list(FinancialFieldVersion.objects.filter(
                    station=site, current=True, active=True, effective_from__isnull=True,
                ).order_by('id'))
                if not pending:
                    self.stdout.write('No active undated financial fields require cutover.')
                    return
                if day < timezone.localdate(timezone=LAGOS):
                    raise CommandError('Use today or a future trading date in Africa/Lagos.')
                require_open(site, day, onward=True)
                for previous in pending:
                    self.stdout.write(f'{previous.key} | {previous.name} | {previous.classification}')
                    if apply:
                        publish_field_version(
                            site, actor, previous=previous, effective_from=day, name=previous.name,
                            classification=previous.classification, active=True, reason=reason,
                        )
        except Http404 as exc:
            raise CommandError('Use an authorized station owner.') from exc
        except ClosedAccountingMonth as exc:
            raise CommandError('The cutover would affect a closed accounting month.') from exc
        action = 'Published' if apply else 'Would publish'
        self.stdout.write(f'{action} {len(pending)} field versions for station {station} from {day}.')
