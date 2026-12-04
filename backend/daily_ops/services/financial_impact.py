"""Frozen, non-current recovery of an individual resolution's financial impact."""
import logging
from django.db import transaction
from django.utils import timezone
from ..models import FinancialAmbiguityResolution, FinancialCalculation, PhysicalCalculation, StageRevision
from .access import lock_station_for_actor
from .stages import official_revisions
from .financial_impact_provenance_v1 import validate_impact

logger = logging.getLogger(__name__)
UNVERIFIED_REASON = 'The attached historical result has no matching retained original impact snapshot and dependencies; its original impact cannot be verified.'


def verified_impact(record, calculation):
    """A revision match alone does not establish original calculation provenance."""
    return calculation is not None and validate_impact(record, calculation)


def capture_impact(station, day, financial_revision):
    """Freeze exact derived input provenance while the station transaction is locked."""
    from .financial import calculate
    operational = official_revisions(station).filter(stage='operational',day__trading_date=day).select_related('day__station', 'equipment_snapshot', 'equipment_resolution').first()
    physical = PhysicalCalculation.objects.filter(station=station,trading_date=day,revision=operational,current=True).first() if operational else None
    try:
        # A savepoint also isolates database errors from the submission itself.
        with transaction.atomic():
            payload = calculate(station, day, operational, financial_revision, physical)
        return {'version':1,'financial_revision':financial_revision.id,'payload':payload}, operational, physical, ''
    except Exception:
        logger.exception('Could not capture original resolution calculation inputs')
        return None, operational, physical, 'Original resolution impact inputs could not be captured; historical impact cannot be reconstructed safely.'


def attach_matching_impact(calculation):
    """Attach an official result only if it exactly matches the frozen impact."""
    if not calculation.financial_revision_id:
        return
    record = FinancialAmbiguityResolution.objects.filter(station_id=calculation.station_id,
        revision_id=calculation.financial_revision_id,result_calculation__isnull=True).first()
    if not record or not verified_impact(record, calculation):
        return
    record.result_calculation = calculation
    record.impact_recovery_status = 'complete' if calculation.status == 'available' else 'partial'
    record.impact_recovery_reason = '' if calculation.status == 'available' else 'Original calculation has incomplete dependencies; see its reasons.'
    record.impact_recovery_at = timezone.now()
    record.impact_recovery_by = calculation.calculated_by
    record.save(update_fields=['result_calculation','impact_recovery_status','impact_recovery_reason','impact_recovery_at','impact_recovery_by'])


@transaction.atomic
def recover_impact(station, record_id, actor):
    """Record one historical result; never alter an official calculation."""
    station = lock_station_for_actor(station, actor, owner_only=True)
    record = FinancialAmbiguityResolution.objects.select_related('revision__day', 'impact_operational_revision', 'impact_physical_calculation', 'result_calculation').filter(pk=record_id,station=station).first()
    if not record:
        return None, None, False
    if record.result_calculation_id:
        if verified_impact(record, record.result_calculation):
            return record, record.result_calculation, False
        if record.impact_recovery_status != 'unavailable' or record.impact_recovery_reason != UNVERIFIED_REASON:
            record.impact_recovery_status = 'unavailable'
            record.impact_recovery_reason = UNVERIFIED_REASON
            record.save(update_fields=['impact_recovery_status', 'impact_recovery_reason'])
        return record, None, False
    snapshot = record.impact_snapshot
    valid = validate_impact(record)
    op, physical = record.impact_operational_revision, record.impact_physical_calculation
    day = record.revision.day.trading_date
    if not valid:
        reason = record.impact_recovery_reason or (
            'Original resolution impact snapshot is incomplete or inconsistent; historical impact cannot be reconstructed safely.'
            if snapshot is not None else
            'Original resolution impact inputs were not retained; historical impact cannot be reconstructed safely.')
        if record.impact_recovery_status == 'unavailable' and record.impact_recovery_reason == reason and record.impact_recovery_at:
            return record, None, False
        record.impact_recovery_status = 'unavailable'; record.impact_recovery_reason = reason
        record.impact_recovery_at = timezone.now(); record.impact_recovery_by = actor
        record.save(update_fields=['impact_recovery_status','impact_recovery_reason','impact_recovery_at','impact_recovery_by'])
        return record, None, False
    payload = snapshot['payload']
    if payload.get('status') not in ('available','partial'):
        record.impact_recovery_status='unavailable'; record.impact_recovery_reason='The retained impact snapshot is invalid.'; record.impact_recovery_at=timezone.now(); record.impact_recovery_by=actor
        record.save(update_fields=['impact_recovery_status','impact_recovery_reason','impact_recovery_at','impact_recovery_by'])
        return record, None, False
    result = FinancialCalculation.objects.create(station=station,trading_date=day,operational_revision=op,
        financial_revision=record.revision,physical_calculation=physical,calculated_by=actor,current=False,
        invalidated_at=timezone.now(),invalidation_reason='Historical resolution impact; not an official current result.',
        status=payload['status'],payload=payload)
    record.result_calculation=result
    record.impact_recovery_status='complete' if result.status == 'available' else 'partial'
    record.impact_recovery_reason='' if result.status == 'available' else 'Original calculation has incomplete dependencies; see its reasons.'
    record.impact_recovery_at=timezone.now()
    record.impact_recovery_by=actor
    record.save(update_fields=['result_calculation','impact_recovery_status','impact_recovery_reason','impact_recovery_at','impact_recovery_by'])
    return record, result, True
