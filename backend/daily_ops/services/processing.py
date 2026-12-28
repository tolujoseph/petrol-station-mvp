"""Calculate saved records straight after they commit, and retry what is outstanding.

Submitted facts are already committed when this runs. RecalculationObligation is
the durable record of what is still pending or failed, so there is no queue.
"""
import logging
from django.db import transaction
from django.http import Http404
from ..models import FinancialCalculation, PhysicalCalculation, RecalculationObligation, StageRevision
from ..stage_models import PROCESSING_FAILED, RESULTS_KEPT_SEPARATELY
from .access import lock_station_for_actor
from .financial import calculate_day as financial_day
from .month_closure import ClosedAccountingMonth, closed_months, require_open
from .physical import RAW_BASIS, calculate, calculate_day as physical_day
from .recalculation_obligations import explain
from .stages import official_revisions

logger = logging.getLogger(__name__)
# Later days recalculated inside one request; the rest stay visibly pending.
MAX_FOLLOWING_DAYS = 14


def not_calculated(status, reason):
    return {'status': status, 'id': None, 'reason': reason, 'reasons': [reason]}


def process_day(station, day, actor, *, owner_only=False):
    """Physical then financial for the day's official revisions; reuses current results."""
    result = {stage: not_calculated('unavailable', 'No reviewed submission.') for stage in ('physical', 'financial')}
    try:
        with transaction.atomic():
            station = lock_station_for_actor(station, actor, owner_only=owner_only)
            require_open(station, day)
            stages = set(official_revisions(station).filter(day__trading_date=day).values_list('stage', flat=True))
            for stage, calculate in (('physical', physical_day), ('financial', financial_day)):
                if not stages or (stage == 'physical' and 'operational' not in stages):
                    continue
                try:
                    calculation, created = calculate(station, day, actor)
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


def process_outstanding(station, actor, *, start=None, after=None, limit=MAX_FOLLOWING_DAYS, owner_only=False):
    """Work through outstanding days in date order, each at most once, up to `limit`."""
    first, results = after, []
    closed = closed_months(station)
    while len(results) < limit:
        day = next((value for value in outstanding_dates(station, start=start, after=after).iterator()
                    if value.replace(day=1) not in closed), None)
        if day is None:
            break
        results.append({'trading_date': day, **process_day(station, day, actor, owner_only=owner_only)})
        after = day
    # Includes anything skipped for a closed month and anything that failed again.
    return results, list(outstanding_dates(station, start=start, after=first))


def outdated_results(station):
    """Current results whose raw difference was stored on an earlier basis, oldest first."""
    rows = PhysicalCalculation.objects.filter(
        station=station, current=True, revision__in=official_revisions(station).values('pk')).order_by('trading_date')
    return [row for row in rows if row.payload.get('raw_difference_basis') != RAW_BASIS]


def raw_differences(payload):
    return {tank['tank']: tank.get('raw_difference') for tank in payload.get('tank_groups', [])}


def preview_replacement(row):
    """Stored and new raw difference per tank; writes nothing."""
    new = raw_differences(calculate(row.revision))
    return [(tank, old, new.get(tank)) for tank, old in raw_differences(row.payload).items()]


@transaction.atomic
def replace_outdated(station, day, actor):
    """Replace one day's results, keeping the earlier versions; any failure keeps them current."""
    lock_station_for_actor(station, actor, owner_only=True)
    physical, _ = physical_day(station, day, actor, replace_basis=True)
    financial, _ = financial_day(station, day, actor)
    return physical, financial


def process_from(station, day, actor):
    """The submitted day, then later days whose results depended on it."""
    result = process_day(station, day, actor)
    following, remaining = process_outstanding(station, actor, after=day, limit=MAX_FOLLOWING_DAYS)
    return {**result, 'following': {'calculated': [row['trading_date'] for row in following], 'pending': remaining}}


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
