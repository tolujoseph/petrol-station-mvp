"""Calculate saved records straight after they commit, and retry what is outstanding.

Submitted facts are already committed when this runs. RecalculationObligation is
the durable record of what is still pending or failed, so there is no queue.
"""
import logging
from datetime import UTC, datetime
from django.db import transaction
from django.db.models import Max, Q
from django.http import Http404
from django.utils import timezone
from ..models import FinancialCalculation, PhysicalCalculation, RecalculationObligation, StageRevision
from ..stage_models import PROCESSING_FAILED, RESULTS_KEPT_SEPARATELY
from .access import lock_station_for_actor
from .financial import calculate as calculate_financial, calculate_day as financial_day
from .month_closure import ClosedAccountingMonth, closed_months, require_open
from .physical import REPLACED_BY_CURRENT_CHECKS, calculate, calculate_day as physical_day, is_outdated
from .recalculation_obligations import explain
from .stages import official_revisions

logger = logging.getLogger(__name__)
# Later days recalculated inside one request; the rest stay visibly pending.
MAX_FOLLOWING_DAYS = 14


def not_calculated(status, reason):
    return {'status': status, 'id': None, 'reason': reason, 'reasons': [reason]}


def process_day(station, day, actor, *, owner_only=False, publishing=False):
    """Physical then financial for the day's official revisions; reuses current results."""
    result = {stage: not_calculated('unavailable', 'No reviewed submission.') for stage in ('physical', 'financial')}
    try:
        with transaction.atomic():
            station = lock_station_for_actor(station, actor, owner_only=owner_only, publishing=publishing)
            require_open(station, day)
            stages = set(official_revisions(station).filter(day__trading_date=day).values_list('stage', flat=True))
            for stage, calculate in (('physical', physical_day), ('financial', financial_day)):
                if not stages or (stage == 'physical' and 'operational' not in stages):
                    continue
                try:
                    calculation, created = calculate(station, day, actor, publishing=publishing)
                except (Http404, ClosedAccountingMonth):
                    raise
                except Exception:
                    logger.exception('%s calculation failed for station %s date %s', stage, station.id, day)
                    result[stage] = not_calculated('failed', 'Calculation failed; retry later.')
                    if stage == 'physical':
                        result['financial'] = not_calculated('unavailable', 'Physical calculation failed; retry dependencies first.')
                    break
                result[stage] = {'status': calculation.status, 'id': calculation.id, 'created': created,
                                 'reasons': explain(calculation.payload)}
            else:
                StageRevision.objects.filter(day__station=station, day__trading_date=day, status='submitted',
                                             calculation_reason=PROCESSING_FAILED).update(calculation_reason=RESULTS_KEPT_SEPARATELY)
    except ClosedAccountingMonth as exc:
        result = {stage: not_calculated('blocked_closed_period', str(exc.detail)) for stage in result}
    return result


def outstanding_dates(station, *, after=None, start=None):
    """Dates with pending or failed work that has a reviewed submission to calculate."""
    official = official_revisions(station).values('day__trading_date')
    rows = RecalculationObligation.objects.filter(station=station, status__in=('pending', 'failed'), trading_date__in=official)
    if after is not None: rows = rows.filter(trading_date__gt=after)
    if start is not None: rows = rows.filter(trading_date__gte=start)
    return rows.order_by('trading_date').values_list('trading_date', flat=True).distinct()


def calculation_failed(row):
    return 'failed' in (row['physical']['status'], row['financial']['status'])


def process_outstanding(station, actor, *, start=None, after=None, limit=MAX_FOLLOWING_DAYS, owner_only=False, publishing=False):
    """Calculate up to `limit` outstanding days, each tried at most once.

    Days go in date order, then those that failed before, least recently tried first, and a failure does not use
    up the limit, so a day that keeps failing never holds back a healthy one. Attempts
    stop at three times the limit in case everything is failing.
    """
    results, tried, closed, never = [], set(), closed_months(station), datetime.min.replace(tzinfo=UTC)
    while len(tried) < limit * 3 and sum(not calculation_failed(row) for row in results) < limit:
        failed = dict(RecalculationObligation.objects.filter(station=station, status='failed').order_by().values_list('trading_date')
                      .annotate(tried_at=Max('updated_at')))
        ready = [day for day in outstanding_dates(station, start=start, after=after) if day not in tried and day.replace(day=1) not in closed]
        if not ready:
            break
        day = min(ready, key=lambda value: (value in failed, failed.get(value, never), value))
        tried.add(day)
        results.append({'trading_date': day, **process_day(station, day, actor, owner_only=owner_only, publishing=publishing)})
    # Includes anything skipped for a closed month and anything that failed again.
    return sorted(results, key=lambda row: row['trading_date']), list(outstanding_dates(station, start=start, after=after))


def outdated_days(station):
    """Dates whose current official results were saved before the current checks, oldest first."""
    official = official_revisions(station).values('pk')
    physical = PhysicalCalculation.objects.filter(station=station, current=True, revision__in=official)
    financial = FinancialCalculation.objects.filter(station=station, current=True).filter(
        Q(financial_revision__in=official) | Q(operational_revision__in=official))
    return sorted({row.trading_date for rows in (physical, financial) for row in rows if is_outdated(row.payload)})


def key_figures(physical, financial):
    """The headline figures of one day's payloads, for comparing saved with new."""
    figures = {}
    def show(name, row, exact, least):
        figures[name], figures[f'{name} short by at least'] = row.get(exact), row.get(least)
    for tank in (physical or {}).get('tank_groups', []): show(f"tank {tank['tank']}", tank, 'raw_difference', 'raw_shortage_at_least')
    if financial:
        for row in financial.get('products', []): show(f"{row['product']} sales", row, 'pump_shortage', 'pump_shortage_at_least')
        show('station sales, net', financial.get('station', {}), 'pump_net_discrepancy', 'pump_net_shortage_at_least')
        show('cash', financial.get('cash', {}), 'cash_discrepancy', 'cash_shortage_at_least')
    return figures


def preview_replacement(station, day):
    """Saved and new headline figures; writes nothing."""
    revisions = {row.stage: row for row in official_revisions(station).filter(day__trading_date=day).select_related('day__station')}
    op, fin = revisions.get('operational'), revisions.get('financial')
    saved = [model.objects.filter(station=station, trading_date=day, current=True).first() for model in (PhysicalCalculation, FinancialCalculation)]
    physical = PhysicalCalculation(station=station, trading_date=day, revision=op, payload=calculate(op)) if op else None
    old = key_figures(*(row.payload if row else None for row in saved))
    new = key_figures(physical.payload if physical else None, calculate_financial(station, day, op, fin, physical))
    return [(name, old.get(name), value) for name, value in new.items()
            if 'at least' not in name or value is not None or old.get(name) is not None]


@transaction.atomic
def replace_outdated(station, day, actor):
    """Replace one day's results, keeping the earlier versions; any failure keeps them current."""
    lock_station_for_actor(station, actor, owner_only=True)
    require_open(station, day)
    physical = PhysicalCalculation.objects.filter(station=station, trading_date=day, current=True).first()
    if physical and is_outdated(physical.payload):
        physical_day(station, day, actor, replace_outdated=True)
    else:
        # The facts are unchanged, so no other day depends on this replacement.
        FinancialCalculation.objects.filter(station=station, trading_date=day, current=True).update(
            current=False, invalidated_at=timezone.now(), invalidation_reason=REPLACED_BY_CURRENT_CHECKS)
    financial_day(station, day, actor)


def process_following(station, day, actor, *, publishing=False):
    """Later days whose results depended on this one; repeat to continue past the limit."""
    done, remaining = process_outstanding(station, actor, after=day, limit=MAX_FOLLOWING_DAYS, publishing=publishing)
    return {'calculated': [row['trading_date'] for row in done if not calculation_failed(row)], 'pending': remaining}


def process_from(station, day, actor, *, publishing=False):
    """The submitted day, then later days whose results depended on it."""
    result = process_day(station, day, actor, publishing=publishing)
    return {**result, 'following': process_following(station, day, actor, publishing=publishing)}


def stored_outcome(station, day):
    """What is recorded for a day now, without calculating anything."""
    obligations = {row.stage: row for row in RecalculationObligation.objects.filter(station=station, trading_date=day)}
    result = {}
    for stage, model in (('physical', PhysicalCalculation), ('financial', FinancialCalculation)):
        row = model.objects.filter(station=station, trading_date=day, current=True).first()
        if row:
            result[stage] = {'status': row.status, 'id': row.id, 'reasons': explain(row.payload)}
        elif stage in obligations:
            result[stage] = not_calculated(obligations[stage].status, obligations[stage].reason)
        else:
            result[stage] = not_calculated('unavailable', 'No reviewed submission.')
    return {**result, 'following': {'calculated': [], 'pending': list(outstanding_dates(station, after=day))}}
