"""Station-locked primitives for independent stage submissions."""
from datetime import timedelta
from django.db.models import F, OuterRef, Subquery
from django.db import transaction
from django.db.models.functions import Coalesce
from ..models import StageRevision, StageReading, VerifiedOpening, PumpTankMapping, DailyEntry


def in_publication_order(revisions):
    return revisions.order_by(Coalesce('published_at', 'submitted_at').desc(), '-id')


def official_revisions(station, include_unreviewed=False):
    latest = in_publication_order(StageRevision.objects.filter(
        day_id=OuterRef('day_id'), stage=OuterRef('stage'), status='submitted',
    ))
    rows = StageRevision.objects.filter(day__station=station, status='submitted').annotate(latest_id=Subquery(latest.values('id')[:1])).filter(id=F('latest_id'))
    if station.operational_cutover:
        rows = rows.filter(day__trading_date__gte=station.operational_cutover)
    return rows if include_unreviewed else rows.filter(needs_equipment_review=False, needs_legacy_review=False)


def opening_values(reading, *, include_unreviewed=False):
    """The one rule for where an opening comes from.

    The latest official closing, unless the owner recorded a replaced meter for this
    date; a verified opening only where nothing earlier exists. Once a station has a
    cutover, `official_revisions` starts there and legacy readings are never read (R07).
    """
    station, day = reading.revision.day.station, reading.revision.day.trading_date
    kind = {'nozzle_id': reading.nozzle_id} if reading.nozzle_id else {'tank_id': reading.tank_id}
    official = official_revisions(station, include_unreviewed=include_unreviewed)
    previous = (StageReading.objects.filter(revision__in=official, revision__stage='operational', revision__day__trading_date__lt=day, **kind)
                .select_related('revision__day').order_by('-revision__day__trading_date', '-id').first())
    before = previous.revision.day.trading_date if previous else None
    legacy = None
    if reading.tank_id and not station.operational_cutover:
        from ..models import TankReading
        from .querysets import official_daily_entry_ids
        # A day with new-stage facts supersedes the old combined calculation.
        superseded_dates = official.filter(stage='operational').values('day__trading_date')
        legacy = (TankReading.objects.filter(tank_id=reading.tank_id, daily_entry_id__in=official_daily_entry_ids(station),
                                             daily_entry__entry_date__lt=day)
                  .exclude(daily_entry__entry_date__in=superseded_dates)
                  .select_related('daily_entry').order_by('-daily_entry__entry_date', '-id').first())
    if legacy and (not previous or legacy.daily_entry.entry_date > before):
        previous, before = None, legacy.daily_entry.entry_date
    else:
        legacy = None
    openings = VerifiedOpening.objects.filter(withdrawn_at__isnull=True)
    verified = openings.filter(trading_date=day, **kind).order_by('-verified_at', '-id').first()
    if previous and reading.nozzle_id and not (verified and verified.meter_replaced):
        # A replacement dated on an unrecorded day opens the next recorded one, if there is only one.
        between = {}
        for row in openings.filter(trading_date__gt=before, trading_date__lt=day, **kind).order_by('verified_at', 'id'):
            between[row.trading_date] = row
        replaced = [row for row in between.values() if row.meter_replaced]
        verified = replaced[0] if len(replaced) == 1 else verified
    if before and not (verified and verified.meter_replaced):
        verified = None
    if verified:
        previous = legacy = None
    value = verified.reading if verified else legacy.closing_reading if legacy else previous.closing if previous else None
    return {'opening': value, 'opening_source': previous, 'legacy_tank_reading': legacy, 'verified_opening': verified,
            'opening_gap': bool(before) and before != day - timedelta(days=1)}


def opening_for(reading, *, persist=True):
    for name, value in opening_values(reading).items():
        setattr(reading, name, value)
    if not persist:
        return
    if reading.nozzle_id:
        day = reading.revision.day.trading_date
        reading.mapping = PumpTankMapping.objects.filter(pump=reading.nozzle.pump, is_current=True, effective_from__lte=day).order_by('-effective_from', '-id').first()
    reading.save(update_fields=['opening', 'opening_source', 'legacy_tank_reading', 'verified_opening', 'opening_gap', 'mapping'])


@transaction.atomic
def invalidate_after_revision(revision):
    """Invalidate legacy results and mark stage dependencies for later review."""
    day = revision.day.trading_date
    from .month_closure import require_open
    require_open(revision.day.station, day, onward=True)
    reason = f'Invalidated by {revision.stage} revision {revision.pk} for {day}; earlier results no longer apply.'
    if not revision.day.station.operational_cutover:
        DailyEntry.objects.filter(station=revision.day.station, status='submitted', entry_date__gte=day, calculation_status='available').update(
            calculation_status='unavailable', calculation_reason=reason)
    from .financial import invalidate as invalidate_financial
    invalidate_financial(revision.day.station, day, reason)
    if revision.stage == 'operational':
        from .physical import invalidate
        invalidate(revision.day.station, day, reason)
        StageRevision.objects.filter(day__station=revision.day.station, day__trading_date__gt=day, stage='operational', status='submitted').update(calculation_status='unavailable', calculation_reason=reason)


def capture_equipment_snapshot(station, actor, day, *, current_sizes=True):
    """Record the equipment in use. For a past day its size and limits then are unknown, not today's."""
    from ..models import EquipmentSnapshot, Nozzle, Tank
    return EquipmentSnapshot.objects.create(
        station=station, effective_from=day, recorded_by=actor,
        nozzle_ids=list(Nozzle.objects.filter(pump__station=station, pump__active=True, active=True).order_by('id').values_list('id', flat=True)),
        tank_ids=list(Tank.objects.filter(station=station, active=True).order_by('id').values_list('id', flat=True)),
        tank_capacities={str(t.id): str(t.capacity) if t.capacity is not None else None for t in Tank.objects.filter(station=station, active=True)} if current_sizes else {},
        tank_thresholds={str(t.id): str(t.low_stock_threshold) if t.low_stock_threshold is not None else None for t in Tank.objects.filter(station=station, active=True)} if current_sizes else {})
