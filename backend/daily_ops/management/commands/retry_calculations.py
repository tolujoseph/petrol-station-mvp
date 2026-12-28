"""Calculate a station's pending and failed days in date order; safe to repeat.

With --outdated, preview or (with --apply) replace current results whose raw fuel
difference was stored before own use and returns were taken out.
"""
import logging

from django.core.management.base import BaseCommand, CommandError
from django.http import Http404

from daily_ops.models import Station, User
from daily_ops.services.access import can_access_station
from daily_ops.services.month_closure import closed_months
from daily_ops.services.processing import outdated_results, preview_replacement, process_outstanding, replace_outdated

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument('--station', type=int, required=True)
        parser.add_argument('--owner', type=int, required=True, help='Authorised owner recorded as having run the calculations.')
        parser.add_argument('--limit', type=int, default=31, help='Most days to calculate in this run.')

        parser.add_argument('--outdated', action='store_true', help='Work on results stored on the earlier raw-difference basis. Previews unless --apply is given.')
        parser.add_argument('--apply', action='store_true', help='With --outdated, save the replacements.')

    def handle(self, *, station, owner, limit, outdated, apply, **options):
        site = Station.objects.filter(pk=station).first()
        actor = User.objects.filter(pk=owner).first()
        if not site or not actor or actor.role != User.Role.OWNER or not can_access_station(actor, site):
            raise CommandError('Use an existing station and its authorized owner.')
        if limit < 1:
            raise CommandError('Use a limit of at least 1.')
        if apply and not outdated:
            raise CommandError('Use --apply only with --outdated.')
        if outdated:
            return self.update_outdated(site, actor, limit, apply)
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

    def update_outdated(self, site, actor, limit, apply):
        rows, closed = outdated_results(site), closed_months(site)
        skipped = [row for row in rows if row.trading_date.replace(day=1) in closed]
        ready = [row for row in rows if row not in skipped]
        failed = []
        for row in ready[:limit]:
            day = row.trading_date
            try:
                if apply:
                    replace_outdated(site, day, actor)
                changes = '; '.join(f'tank {tank}: {old} -> {new}' for tank, old, new in preview_replacement(row))
            except Http404 as exc:
                raise CommandError('The owner no longer has access to this station.') from exc
            except Exception:
                logger.exception('Replacing the outdated result failed for station %s date %s', site.pk, day)
                failed.append(str(day))
                continue
            self.stdout.write(f"{day}: {'replaced' if apply else 'would replace'}; {changes}")
        for row in skipped:
            self.stdout.write(f'{row.trading_date}: not changed; the accounting month is closed.')
        done = len(ready[:limit]) - len(failed)
        self.stdout.write(f"{'Replaced' if apply else 'Would replace'} {done} day(s); {len(ready) - (done if apply else 0)} open and {len(skipped)} closed day(s) are on the earlier basis.")
        if failed:
            raise CommandError('The earlier results were kept because calculation failed for: ' + ', '.join(failed))
