"""The date from which a station's daily records count, and what it needs first."""
from ..models import EquipmentSnapshot, HistoricalEquipmentResolution, Nozzle, StageRevision, Tank, VerifiedOpening
from .month_closure import require_open


class NotReady(Exception):
    """The station cannot start on this date; the message says why."""


def equipment_on(station, day):
    """Nozzle and tank IDs recorded as in use on the day, or None."""
    resolution = HistoricalEquipmentResolution.objects.filter(station=station, trading_date=day).order_by('-id').first()
    config = resolution or EquipmentSnapshot.objects.filter(station=station, effective_from__lte=day).order_by('-effective_from', '-id').first()
    return config if config and config.nozzle_ids and config.tank_ids else None


def records_from(station, day):
    return StageRevision.objects.filter(day__station=station, day__trading_date__gte=day)


def missing_openings(config, day):
    """(kind, IDs) for equipment with no verified reading on the day."""
    for kind, ids in (('nozzle', config.nozzle_ids), ('tank', config.tank_ids)):
        observed = VerifiedOpening.objects.filter(trading_date=day, withdrawn_at__isnull=True,
                                                  **{f'{kind}_id__in': ids}).values_list(f'{kind}_id', flat=True)
        yield kind, sorted(set(ids) - set(observed))


def check_start(station, day):
    """Raise NotReady unless the locked station can start on the day."""
    if station.operational_cutover:
        raise NotReady('An operational cutover is already recorded.')
    require_open(station, day, onward=True)
    if records_from(station, day).exists():
        raise NotReady('Existing stage activity on or after the date requires owner review before cutover.')
    config = equipment_on(station, day)
    if not config:
        raise NotReady('Verify the dated equipment configuration first.')
    for kind, missing in missing_openings(config, day):
        if missing:
            raise NotReady(f'Missing verified {kind} openings: {missing}')


def start(station, day):
    check_start(station, day)
    station.operational_cutover = day
    station.save(update_fields=['operational_cutover'])


def names(config):
    """What an owner calls each nozzle and tank, in the order they are read."""
    return {
        'nozzles': [{'id': row.id, 'name': f'{row.pump.label}, {row.label}', 'product_type': row.pump.product_type} for row in
                    Nozzle.objects.filter(pk__in=config.nozzle_ids).select_related('pump').order_by('pump_id', 'id')],
        'tanks': [{'id': row.id, 'name': row.label, 'product_type': row.product_type} for row in Tank.objects.filter(pk__in=config.tank_ids).order_by('id')],
    }
