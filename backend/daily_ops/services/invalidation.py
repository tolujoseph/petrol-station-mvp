"""Conservative invalidation pending dependency-aware recalculation."""
from ..models import DailyEntry


def invalidate_downstream_results(entry):
    """Mark later calculations unavailable without altering their saved results.

    The caller must hold the station lock and transaction used for submission.
    Any later result can depend on prior official closing readings; until the
    dependency engine exists we invalidate all later station results.
    """
    reason = (f'Calculation invalidated by submitted entry {entry.pk} for '
              f'{entry.entry_date}; downstream recalculation is not yet available.')
    return DailyEntry.objects.filter(
        station_id=entry.station_id,
        status=DailyEntry.Status.SUBMITTED,
        entry_date__gt=entry.entry_date,
        calculation_status=DailyEntry.CalculationStatus.AVAILABLE,
    ).update(calculation_status=DailyEntry.CalculationStatus.UNAVAILABLE,
             calculation_reason=reason)
