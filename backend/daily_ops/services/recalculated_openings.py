"""Derive inherited openings from current submitted sources without editing facts."""
from copy import copy
from datetime import timedelta
from ..models import StageReading, TankReading, VerifiedOpening
from .querysets import official_daily_entry_ids
from .stages import official_revisions


def resolve_opening(reading):
    revision = reading.revision
    station = revision.day.station
    day = revision.day.trading_date
    key = {'nozzle_id': reading.nozzle_id} if reading.nozzle_id else {'tank_id': reading.tank_id}
    latest = (StageReading.objects.filter(revision__in=official_revisions(station, include_unreviewed=True),
                revision__stage='operational', revision__day__trading_date__lt=day, **key)
                .select_related('revision__day').order_by('-revision__day__trading_date', '-id').first())
    legacy = None
    if reading.tank_id:
        superseded = official_revisions(station, include_unreviewed=True).filter(stage='operational').values('day__trading_date')
        legacy = (TankReading.objects.filter(tank_id=reading.tank_id,
                    daily_entry_id__in=official_daily_entry_ids(station), daily_entry__entry_date__lt=day)
                  .exclude(daily_entry__entry_date__in=superseded).select_related('daily_entry')
                  .order_by('-daily_entry__entry_date', '-id').first())
    derived = copy(reading)
    derived.opening = None
    derived.opening_source_id = None
    derived.legacy_tank_reading_id = None
    derived.verified_opening_id = None
    derived.opening_gap = False
    derived._opening_invalidated = False
    if legacy and (not latest or legacy.daily_entry.entry_date > latest.revision.day.trading_date):
        derived.opening = legacy.closing_reading
        derived.legacy_tank_reading_id = legacy.id
        derived.opening_gap = legacy.daily_entry.entry_date != day - timedelta(days=1)
    elif latest:
        if latest.revision.needs_equipment_review or latest.revision.needs_legacy_review:
            derived._opening_invalidated = True
        else:
            derived.opening = latest.closing
            derived.opening_source_id = latest.id
            derived.opening_gap = latest.revision.day.trading_date != day - timedelta(days=1)
    else:
        verified = VerifiedOpening.objects.filter(trading_date=day, **key).order_by('-verified_at', '-id').first()
        if verified:
            derived.opening = verified.reading
            derived.verified_opening_id = verified.id
        else:
            derived._opening_invalidated = True
    return derived
