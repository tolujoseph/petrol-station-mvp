"""Calculate a station's pending and failed days in date order; safe to repeat."""
from django.core.management.base import BaseCommand, CommandError
from django.http import Http404

from daily_ops.models import Station, User
from daily_ops.services.access import can_access_station
from daily_ops.services.processing import process_outstanding


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument('--station', type=int, required=True)
        parser.add_argument('--owner', type=int, required=True, help='Authorised owner recorded as having run the calculations.')
        parser.add_argument('--limit', type=int, default=31, help='Most days to calculate in this run.')

    def handle(self, *, station, owner, limit, **options):
        site = Station.objects.filter(pk=station).first()
        actor = User.objects.filter(pk=owner).first()
        if not site or not actor or actor.role != User.Role.OWNER or not can_access_station(actor, site):
            raise CommandError('Use an existing station and its authorized owner.')
        if limit < 1:
            raise CommandError('Use a limit of at least 1.')
        try:
            results, remaining = process_outstanding(site, actor, limit=limit, owner_only=True)
        except Http404 as exc:
            raise CommandError('The owner no longer has access to this station.') from exc
        for row in results:
            self.stdout.write(f"{row['trading_date']}: physical {row['physical']['status']}, financial {row['financial']['status']}")
        self.stdout.write(f'Calculated {len(results)} day(s); {len(remaining)} still pending or failed.')
        failed = [str(row['trading_date']) for row in results if 'failed' in (row['physical']['status'], row['financial']['status'])]
        if failed:
            raise CommandError('Calculation failed for: ' + ', '.join(failed))
