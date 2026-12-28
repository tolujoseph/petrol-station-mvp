"""Conservative invalidation pending dependency-aware recalculation."""
from ..models import DailyEntry


def invalidate_downstream_results(entry):
    """Mark later calculations unavailable without altering their saved results.

    The caller must hold the station lock and transaction used for submission.
    Any later result can depend on prior official closing readings; so
    every later station result is invalidated.
    """
    reason = (f'Calculation invalidated by submitted entry {entry.pk} for '
              f'{entry.entry_date}; earlier results no longer apply.')
    return DailyEntry.objects.filter(
        station_id=entry.station_id,
        status=DailyEntry.Status.SUBMITTED,
        entry_date__gt=entry.entry_date,
        calculation_status=DailyEntry.CalculationStatus.AVAILABLE,
    ).update(calculation_status=DailyEntry.CalculationStatus.UNAVAILABLE,
             calculation_reason=reason)
