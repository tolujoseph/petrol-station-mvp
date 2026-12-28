"""Station-locked recalculation obligations shared by invalidation and retries."""
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from ..models import RecalculationObligation, StageRevision, Station
from .access import lock_station_for_actor
from .month_closure import require_open


@transaction.atomic
def invalidate_obligations(station, day, stage, reason):
    Station.objects.select_for_update(no_key=True).get(pk=station.pk)
    revisions = StageRevision.objects.filter(day__station=station, day__trading_date__gte=day, status='submitted')
    if stage == 'physical': revisions = revisions.filter(stage='operational')
    dates = revisions.order_by().values_list('day__trading_date', flat=True).distinct()
    for affected in dates:
        row, created = RecalculationObligation.objects.get_or_create(station=station, trading_date=affected, stage=stage,
            defaults={'status':'pending', 'reason':reason})
        if not created and row.status == 'pending':
            continue
        from .alerts import schedule_refresh
        schedule_refresh(station.id, affected)
        if not created:
            RecalculationObligation.objects.filter(pk=row.pk).update(status='pending', reason=reason,
                result_id=None, updated_at=timezone.now())


def explain(payload):
    """Every reason a result is not complete, including those held per product or tank."""
    reasons = list(payload.get('reasons', []))
    if payload.get('status') != 'available':
        for key, name in (('tank_groups', 'tank'), ('products', 'product')):
            for item in payload.get(key, []):
                label = f"Tank {item.get(name)}" if name == 'tank' else item.get(name)
                reasons += [f'{label}: {reason}' for reason in item.get('reasons', [])]
        # A nozzle's own reason names the reading to check; one its tank already gives is not repeated.
        given = {reason for tank in payload.get('tank_groups', []) for reason in tank.get('reasons', [])}
        reasons += [f"Nozzle {item.get('nozzle')}: {reason}" for item in payload.get('nozzles', [])
                    for reason in item.get('reasons', []) if reason not in given]
    return list(dict.fromkeys(reasons))


@transaction.atomic
def record_attempt(station, day, stage, actor, *, result=None, failure='', publishing=False):
    station = lock_station_for_actor(station, actor, publishing=publishing)
    require_open(station, day)
    row, _ = RecalculationObligation.objects.get_or_create(station=station, trading_date=day, stage=stage)
    status = result.status if result else 'failed'
    reason = '; '.join(explain(result.payload)) if result else failure
    RecalculationObligation.objects.filter(pk=row.pk).update(status=status, reason=reason,
        result_id=result.id if result else None, attempts=F('attempts')+1, last_actor=actor, updated_at=timezone.now())
    from .alerts import schedule_refresh
    schedule_refresh(station.id, day)
