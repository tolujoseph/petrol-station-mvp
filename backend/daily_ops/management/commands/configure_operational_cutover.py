"""Preview or activate a station's verified opening boundary and pilot restrictions."""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.http import Http404

from daily_ops.api.business_dates import query_date
from daily_ops.models import (
    EquipmentSnapshot, HistoricalEquipmentResolution, StageRevision, Station, User, VerifiedOpening,
)
from daily_ops.services.access import lock_station_for_actor
from daily_ops.services.month_closure import ClosedAccountingMonth, require_open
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
                if site.operational_cutover:
                    raise CommandError('An operational cutover is already recorded.')
                require_open(site, day, onward=True)
                if StageRevision.objects.filter(day__station=site, day__trading_date__gte=day).exists():
                    raise CommandError('Existing stage activity on or after the date requires owner review before cutover.')
                resolution = HistoricalEquipmentResolution.objects.filter(station=site, trading_date=day).order_by('-id').first()
                config = resolution or EquipmentSnapshot.objects.filter(
                    station=site, effective_from__lte=day,
                ).order_by('-effective_from', '-id').first()
                if not config or not config.nozzle_ids or not config.tank_ids:
                    raise CommandError('Verify the dated equipment configuration first.')
                for kind, ids in [('nozzle', config.nozzle_ids), ('tank', config.tank_ids)]:
                    observed = VerifiedOpening.objects.filter(
                        trading_date=day, withdrawn_at__isnull=True, **{f'{kind}_id__in': ids},
                    ).values_list(f'{kind}_id', flat=True)
                    if missing := sorted(set(ids) - set(observed)):
                        raise CommandError(f'Missing verified {kind} openings: {missing}')
                if apply:
                    site.operational_cutover = day
                    site.save(update_fields=['operational_cutover'])
        except Http404 as exc:
            raise CommandError('Use an authorized station owner.') from exc
        except ClosedAccountingMonth as exc:
            raise CommandError('The date affects a closed accounting month.') from exc
        self.stdout.write(f'{"Activated" if apply else "Ready for"} station {station} cutover on {day}.')
