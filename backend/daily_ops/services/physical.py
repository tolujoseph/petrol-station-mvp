"""Physical reconciliation of one official operational revision.

Amounts remain Decimal until the boundary; the JSON snapshot stores decimal
strings without rounding. No database writes occur during calculation.
"""
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from django.core.exceptions import ValidationError
from django.core.validators import DecimalValidator
from django.db import transaction
from django.http import Http404
from django.utils import timezone
from ..models import PhysicalCalculation, ProductReconciliationSettings, EquipmentSnapshot, TankCapacityAttestation, TankThresholdAttestation
from .access import lock_station_for_actor
from .calculations import calibration_volume, chargeable_pump_volume
from .month_closure import ClosedAccountingMonth, require_open
from .stages import official_revisions
from .submission_answers import unanswered_categories

ZERO = Decimal('0')
# Raw difference = chargeable pump volume - sales-related tank volume (R10).
# Results without this key compared raw pump movement with raw tank movement.
RAW_BASIS = 'chargeable_minus_sales_related'
# Raised whenever a saved physical or financial result gains or changes a figure or a
# check. Results saved under another number, or none, are outdated until replaced.
PAYLOAD_VERSION = 5
REPLACED_BY_CURRENT_CHECKS = 'Replaced by a result with the current checks.'


def is_outdated(payload):
    return payload.get('payload_version') != PAYLOAD_VERSION


def above_capacity(tank):
    """Saved readings and deliveries of one tank that are more than it can hold."""
    found = [{'reading': key, 'litres': tank[key], 'capacity': tank['capacity']} for key in ('opening', 'closing') if tank.get(f'{key}_capacity_exceeded')]
    return found + [{'reading': 'delivery', 'litres': row['litres'], 'capacity': tank['capacity'], 'delivery': row['delivery'], 'bought': bought}
                    for key, bought in (('deliveries_above_capacity', False), ('purchases_above_capacity', True)) for row in tank.get(key, [])]


def raw_basis_applies(payload, tank=None):
    """Whether stored raw differences follow RAW_BASIS; a tank without own use or returns is the same either way."""
    if payload.get('raw_difference_basis') == RAW_BASIS:
        return True
    tanks = [tank] if tank else payload.get('tank_groups', [])
    return not any(Decimal(str(item.get(key) or 0)) for item in tanks for key in ('returned', 'non_sales_consumed'))


def serial(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: serial(v) for k, v in value.items()}
    if isinstance(value, list):
        return [serial(v) for v in value]
    return value


@transaction.atomic
def invalidate(station, day, reason):
    require_open(station, day, onward=True)
    from .recalculation_obligations import invalidate_obligations
    invalidate_obligations(station, day, 'physical', reason)
    from .financial import invalidate as invalidate_financial
    invalidate_financial(station, day, reason)
    PhysicalCalculation.objects.filter(station=station, trading_date__gte=day, current=True).update(
        current=False, invalidated_at=timezone.now(), invalidation_reason=reason)


def capacity_for(revision, tank):
    day = revision.day.trading_date
    attestation = TankCapacityAttestation.objects.filter(tank=tank, trading_date=day).order_by('-id').first()
    snapshot = revision.equipment_snapshot or EquipmentSnapshot.objects.filter(station=revision.day.station, effective_from__lte=day).order_by('-effective_from', '-id').first()
    capacities = snapshot.tank_capacities if snapshot else None
    value = attestation.capacity if attestation else (capacities.get(str(tank.id)) if isinstance(capacities, dict) else None)
    # Legacy JSON may contain null, malformed or non-finite values. Never fall
    # back to mutable equipment configuration or silently accept corrupt data.
    try:
        if value is None or isinstance(value, bool):
            raise ValueError('Missing or invalid capacity')
        capacity = Decimal(str(value))
        if not capacity.is_finite() or capacity <= 0:
            raise ValueError('Capacity must be finite and positive')
        DecimalValidator(max_digits=14, decimal_places=2)(capacity)
    except (InvalidOperation, ValueError, TypeError, ValidationError):
        capacity = None
    return capacity, capacity is not None, snapshot if not attestation else None, attestation, value is not None and capacity is None


def threshold_for(station, tank, day, snapshot=None):
    attestation = TankThresholdAttestation.objects.filter(tank=tank, trading_date=day).order_by('-id').first()
    snapshot = snapshot or EquipmentSnapshot.objects.filter(station=station, effective_from__lte=day).order_by('-effective_from', '-id').first()
    thresholds = snapshot.tank_thresholds if snapshot else None
    value = attestation.threshold if attestation else (thresholds.get(str(tank.id)) if isinstance(thresholds, dict) else None)
    try:
        if value is None or isinstance(value, bool):
            raise ValueError('Missing threshold')
        threshold = Decimal(str(value))
        if not threshold.is_finite() or threshold < 0:
            raise ValueError('Invalid threshold')
        DecimalValidator(max_digits=14, decimal_places=2)(threshold)
    except (InvalidOperation, ValueError, TypeError, ValidationError):
        threshold = None
    return threshold, snapshot if not attestation else None, attestation


def with_current_thresholds(row):
    """The saved result with low-stock limits attested since. A limit is not an input to any figure."""
    if not row.current:
        return row.payload
    latest = {}
    for item in TankThresholdAttestation.objects.filter(tank__station_id=row.station_id, trading_date=row.trading_date).order_by('id'):
        latest[item.tank_id] = item
    tanks = [tank if not (item := latest.get(tank['tank'])) else
             {**tank, 'low_stock_threshold': str(item.threshold), 'threshold_snapshot': None, 'threshold_attestation': item.id,
              'low_stock_assessment_reason': None, 'low_stock': Decimal(tank['closing']) <= item.threshold}
             for tank in row.payload.get('tank_groups', [])]
    return {**row.payload, 'tank_groups': tanks} if latest else row.payload


def calculate(revision):
    day, station = revision.day.trading_date, revision.day.station
    config = revision.equipment_resolution or revision.equipment_snapshot
    pilot = bool(station.operational_cutover and day >= station.operational_cutover)
    reasons = []
    nozzles, pumps, tanks, products, deliveries = [], [], [], [], []
    rows = list(revision.readings.select_related('nozzle__pump', 'tank', 'mapping__tank', 'opening_source__revision__day'))
    if revision.calculation_reason.startswith('Invalidated by'):
        from .recalculated_openings import resolve_opening
        rows = [resolve_opening(reading) for reading in rows]
    nrows = {r.nozzle_id: r for r in rows if r.nozzle_id}
    trows = {r.tank_id: r for r in rows if r.tank_id}
    if not config or revision.needs_equipment_review or revision.needs_legacy_review:
        reasons.append('Equipment applicability or legacy lineage requires owner review.')
    if config and (set(config.nozzle_ids) != set(nrows) or set(config.tank_ids) != set(trows)):
        reasons.append('Readings do not match the dated equipment applicability.')
    by_pump = defaultdict(list)
    for r in nrows.values():
        why = []
        if r.opening is None: why.append('Opening reading is missing.')
        if r.opening_gap: why.append('Intervening trading date is missing.')
        if getattr(r, '_opening_invalidated', False): why.append('Opening dependency could not be reliably resolved after a historical correction.')
        if (not r.mapping_id or r.mapping.pump_id != r.nozzle.pump_id or r.mapping.tank_id not in trows
                or r.mapping.effective_from > day or r.mapping.tank.station_id != station.id
                or r.mapping.tank.product_type != r.nozzle.pump.product_type):
            why.append('Applicable pump-to-tank mapping is missing.')
        movement = r.closing - r.opening if r.opening is not None else None
        if movement is not None and movement < ZERO: why.append('Negative cumulative meter movement; investigate reading or equipment.')
        item = {'nozzle': r.nozzle_id, 'pump': r.nozzle.pump_id, 'reading': r.id, 'opening': r.opening,
                'closing': r.closing, 'opening_derived': hasattr(r, '_opening_invalidated'), 'opening_source': r.opening_source_id, 'legacy_tank_reading': r.legacy_tank_reading_id,
                'verified_opening': r.verified_opening_id, 'mapping': r.mapping_id,
                'movement': movement, 'lower_confirmed': r.lower_confirmed, 'status': 'unavailable' if why else 'available', 'reasons': why}
        nozzles.append(item); by_pump[r.nozzle.pump_id].append((r, item))
    for pump_id, group in by_pump.items():
        mapping_ids = {r.mapping_id for r, _ in group}
        valid = all(i['status'] == 'available' for _, i in group) and len(mapping_ids) == 1
        mapping = group[0][0].mapping if len(mapping_ids) == 1 else None
        if mapping and (mapping.tank_id not in trows or mapping.tank.product_type != group[0][0].nozzle.pump.product_type or mapping.effective_from > day):
            mapping = None
        pumps.append({'pump': pump_id, 'tank': mapping.tank_id if mapping else None,
                      'mapping': mapping.id if mapping else None, 'nozzles': [i['nozzle'] for _, i in group],
                      'movement': sum((i['movement'] for _, i in group), ZERO) if valid else None,
                      'status': 'available' if valid else 'unavailable',
                      'reasons': [] if valid else ['Nozzle movement or mapping is unavailable or inconsistent.']})
    tank_deliveries, tank_moves = defaultdict(list), defaultdict(list)
    stray_deliveries, unmetered_use = defaultdict(list), defaultdict(lambda: ZERO)
    for d in revision.deliveries.select_related('tank'):
        if d.tank_id not in trows: stray_deliveries[d.tank.product_type].append(d.received)
        tank_deliveries[d.tank_id].append(d)
        deliveries.append({'id': d.id, 'tank': d.tank_id, 'product': d.tank.product_type, 'tank_in_use': d.tank_id in trows, 'delivery_date': d.delivery_date.isoformat(),
                           'attribution_valid': d.delivery_date == day,
                           'attribution_reason': None if d.delivery_date == day else 'Delivery date differs from trading date; submit a reasoned correction.',
                           'purchased': d.purchased, 'received': d.received,
                           'shortage': d.purchased-d.received, 'tolerance': ZERO,
                           'discrepancy': d.purchased != d.received, 'supplier': d.supplier, 'reference': d.reference})
    claims, stray_use, stray = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO), []
    for m in revision.movements.select_related('tank'):
        tank_moves[m.tank_id].append(m)
        if m.kind == 'return' or m.through_nozzle: claims[m.tank.product_type] += m.quantity
        else: unmetered_use[m.tank.product_type] += m.quantity
        if m.tank_id not in trows and m.quantity:
            stray.append({'tank': m.tank_id, 'product': m.tank.product_type, 'claimed': m.quantity, 'moved': ZERO})
            if m.kind != 'return': stray_use[m.tank.product_type] += m.quantity
    if (set(tank_deliveries) | set(tank_moves)) - set(trows):
        reasons.append('A delivery or movement refers to a tank without an applicable reading.')
    # Litres each tank's nozzles recorded, and those of nozzles that no tank can be tied to.
    tank_metered, loose_metered = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    for values in by_pump.values():
        for row, item in values:
            if item['movement'] is None or item['movement'] <= ZERO or row.opening_gap or getattr(row, '_opening_invalidated', False): continue
            if row.mapping_id and row.mapping.tank_id in trows: tank_metered[row.mapping.tank_id] += item['movement']
            else: loose_metered[row.nozzle.pump.product_type] += item['movement']
    held = defaultdict(list)
    for r in trows.values():
        tank, why = r.tank, []
        capacity, known, snapshot, attestation, capacity_invalid = capacity_for(revision, tank)
        threshold, threshold_snapshot, threshold_attestation = threshold_for(station, tank, day, revision.equipment_snapshot)
        if capacity_invalid: why.append('Recorded historical tank capacity is invalid; an owner must correct it for this date.')
        settings = ProductReconciliationSettings.objects.filter(station=station, product_type=tank.product_type, effective_from__lte=day).order_by('-effective_from', '-id').first()
        related_pumps = [p for p in pumps if p['tank'] == tank.id]
        # An unmapped pump cannot safely be allocated to any tank of its product.
        unassigned = any(p['tank'] is None and by_pump[p['pump']][0][0].nozzle.pump.product_type == tank.product_type for p in pumps)
        if r.opening is None: why.append('Opening stock is missing.')
        if r.opening_gap: why.append('Intervening trading date is missing.')
        if getattr(r, '_opening_invalidated', False): why.append('Opening dependency could not be reliably resolved after a historical correction.')
        if not settings: why.append('Applicable product reconciliation settings are missing.')
        if unassigned or any(p['status'] != 'available' for p in related_pumps): why.append('Pump movement or tank mapping is unavailable.')
        ds, ms = tank_deliveries[tank.id], tank_moves[tank.id]
        invalid_deliveries = [d for d in ds if d.delivery_date != day]
        received = sum((d.received for d in ds if d.delivery_date == day), ZERO)
        if invalid_deliveries: why.append('Delivery date differs from trading date; submit a reasoned operational correction.')
        returned = sum((m.quantity for m in ms if m.kind == 'return'), ZERO)
        consumed = sum((m.quantity for m in ms if m.kind != 'return'), ZERO)
        through = sum((m.quantity for m in ms if m.kind != 'return' and m.through_nozzle), ZERO)
        unattributed_return = any(m.kind == 'return' and not m.through_nozzle and m.quantity for m in ms)
        if unattributed_return: why.append('Returned fuel lacks pump attribution.')
        raw_tank = r.opening + received-r.closing if r.opening is not None and not invalid_deliveries else None
        raw_pump = sum((p['movement'] for p in related_pumps), ZERO) if not unassigned and all(p['movement'] is not None for p in related_pumps) else None
        if raw_tank is not None and raw_tank < ZERO: why.append('Negative tank movement; investigate stock or deliveries.')
        if raw_tank is not None and consumed > raw_tank: why.append('Non-sales consumption exceeds tank movement.')
        chargeable = None
        if raw_pump is not None:
            try:
                chargeable = chargeable_pump_volume(raw_pump, returned, through)
            except ValueError as exc:
                why.append(str(exc))
        # Each non-sales litre leaves both sides once: metered use and returns leave the
        # pump side, all recorded consumption leaves the tank side.
        raw_chargeable = chargeable if not unattributed_return else None
        raw_sales = raw_tank-consumed if raw_tank is not None and consumed <= raw_tank else None
        opening_exceeded = r.opening > capacity if r.opening is not None and capacity is not None else None
        closing_exceeded = r.closing > capacity if capacity is not None else None
        if opening_exceeded: why.append('Opening stock exceeds historical tank capacity.')
        if closing_exceeded: why.append('Closing stock exceeds historical tank capacity.')
        oversized = [{'delivery': d.id, 'litres': d.received} for d in ds if capacity is not None and d.received > capacity]
        overbought = [{'delivery': d.id, 'litres': d.purchased} for d in ds if capacity is not None and d.purchased > capacity and d.purchased != d.received]
        if oversized: why.append('Delivery exceeds historical tank capacity.')
        valid = not why
        sales = raw_tank-consumed if valid else None
        # The pump side stands on the nozzle readings alone, whatever is wrong with the tank side.
        chargeable = raw_chargeable
        raw_valid = (r.opening is not None and not r.opening_gap and not getattr(r, '_opening_invalidated', False) and not unassigned
                     and all(p['status'] == 'available' for p in related_pumps) and raw_chargeable is not None and raw_sales is not None
                     and not capacity_invalid and not opening_exceeded and not closing_exceeded and not oversized)
        raw_diff = raw_chargeable-raw_sales if raw_valid else None
        opening_known = r.opening is not None and not r.opening_gap and not getattr(r, '_opening_invalidated', False)
        most = r.opening + sum((d.received for d in ds), ZERO) - r.closing if opening_known else None
        exceeded = []
        if raw_pump is not None and returned + through > raw_pump:
            exceeded.append({'basis': 'meter', 'claimed': returned + through, 'moved': raw_pump})
        # A reading or delivery the tank cannot hold proves nothing, so nothing is measured against it.
        possible = not opening_exceeded and not closing_exceeded and not oversized
        if possible and most is not None and ZERO <= most < consumed:
            exceeded.append({'basis': 'tank', 'claimed': consumed, 'moved': most})
        # The most fuel this tank can have held; no single reading or delivery is more than its
        # capacity, and an unknown opening was at most a full tank. Returns above the meter are not believed.
        above_stock = None
        if opening_known or capacity is not None:
            most_held = (returned if returned + through <= tank_metered[tank.id] else ZERO) + sum((min(value, capacity) if capacity is not None else value for value in (
                r.opening if opening_known else capacity, *(d.received for d in ds), *stray_deliveries[tank.product_type])), ZERO)
            held[tank.product_type].append(most_held)
            # Meters normally read a little over the fuel that left; the calibration rate is that allowance.
            if tank_metered[tank.id] > most_held * (1 + (settings.calibration_rate if settings else ZERO)):
                above_stock = {'claimed': tank_metered[tank.id], 'moved': most_held}
        # The shortage left when every claim is believed as far as it helps: deliveries on another
        # date never arrived and no fuel came back. "Through a nozzle" is believed unless the
        # claims are more than the nozzles pumped; then all own use may have left the tank directly.
        shortage_least = None
        if raw_diff is None and opening_known and raw_pump is not None and possible:
            contradicted = returned + through > raw_pump
            shortage_least = r.opening + received - r.closing - raw_pump - (consumed if contradicted else consumed - through) - stray_use[tank.product_type]
            shortage_least = shortage_least if shortage_least > ZERO else None
        calibration = calibration_volume(sales, settings.calibration_rate) if valid else None
        expected = sales+calibration if valid else None
        adjusted = expected-chargeable if valid else None
        rate = (chargeable/sales)-Decimal('1') if valid and sales != ZERO else None
        raw_tolerance = Decimal('1') if pilot else settings.physical_tolerance if settings else None
        least_exceeds = shortage_least > raw_tolerance if shortage_least is not None and raw_tolerance is not None else None
        tanks.append({'tank': tank.id, 'product': tank.product_type, 'reading': r.id, 'opening': r.opening,
            'opening_derived': hasattr(r, '_opening_invalidated'), 'opening_source': r.opening_source_id, 'legacy_tank_reading': r.legacy_tank_reading_id, 'verified_opening': r.verified_opening_id,
            'delivered': received if not invalid_deliveries else None, 'known_delivered_subtotal': received, 'closing': r.closing, 'capacity': capacity, 'capacity_known': known, 'capacity_snapshot': snapshot.id if snapshot and not attestation else None, 'capacity_attestation': attestation.id if attestation else None, 'opening_capacity_exceeded': opening_exceeded, 'closing_capacity_exceeded': closing_exceeded, 'deliveries_above_capacity': oversized, 'purchases_above_capacity': overbought, 'pumped_above_stock': above_stock, 'low_stock_threshold': threshold, 'threshold_snapshot': threshold_snapshot.id if threshold_snapshot else None,
            'threshold_attestation': threshold_attestation.id if threshold_attestation else None,
            'low_stock_assessment_reason': 'Historical low-stock threshold is unknown; an owner may attest it.' if threshold is None else None,
            'low_stock': r.closing <= threshold if threshold is not None else None,
            'capacity_exceeded': closing_exceeded,
            'capacity_utilisation': r.closing/capacity if capacity else None,
            'tank_movement': raw_tank, 'pump_movement': raw_pump, 'returned': returned, 'non_sales_consumed': consumed,
            'non_sales_through_pumps': through, 'movement_ids': [m.id for m in ms], 'delivery_ids': [d.id for d in ds],
            'pump_ids': [p['pump'] for p in related_pumps], 'settings': settings.id if settings else None,
            'sales_related_tank_volume': sales, 'chargeable_pump_volume': chargeable, 'raw_difference': raw_diff,
            'raw_shortage_at_least': shortage_least, 'raw_shortage_at_least_exceeds_tolerance': least_exceeds,
            'tank_movement_at_most': most, 'movements_exceeding_fuel': exceeded,
            'raw_within_tolerance': abs(raw_diff) <= raw_tolerance if raw_diff is not None and raw_tolerance is not None else None,
            'calibration_rate': settings.calibration_rate if settings else None,
            'calibration_tolerance': settings.calibration_tolerance if settings else None,
            'physical_tolerance': raw_tolerance,
            'calibration_volume': calibration, 'expected_sales_volume': expected, 'adjusted_shortage': adjusted,
            'observed_calibration_rate': rate,
            'adjusted_within_tolerance': abs(rate-settings.calibration_rate) <= settings.calibration_tolerance if rate is not None else None,
            'percentage_reason': 'Sales-related tank volume is zero.' if valid and rate is None else None,
            'status': 'available' if valid else 'unavailable', 'reasons': why})
    for product in sorted({t['product'] for t in tanks}):
        group = [t for t in tanks if t['product'] == product]
        valid = (not reasons and all(t['status'] == 'available' for t in group)
                 and all(item['status'] == 'available' for row, item in (pair for values in by_pump.values() for pair in values) if row.nozzle.pump.product_type == product))
        readings = [(row, item) for values in by_pump.values() for row, item in values if row.nozzle.pump.product_type == product]
        pump_side = not reasons and all(item['status'] == 'available' for _, item in readings) and all(t['chargeable_pump_volume'] is not None for t in group)
        metered = sum((item['movement'] for row, item in readings if item['movement'] is not None and item['movement'] > ZERO
                       and not row.opening_gap and not getattr(row, '_opening_invalidated', False)), ZERO)
        broken = {item['basis'] for t in group for item in t['movements_exceeding_fuel']}
        # Nozzles without a tank can only be compared with every tank of their fuel.
        loose, most_fuel = loose_metered[product], sum(held[product], ZERO)
        loose_above = loose > most_fuel * (1 + max(t['calibration_rate'] or ZERO for t in group)) if len(held[product]) == len(group) else False
        believed = metered - (loose if loose_above else ZERO) - sum((t['pumped_above_stock']['claimed'] for t in group if t['pumped_above_stock']), ZERO)
        meter_impossible = believed != metered
        # Own use above what left the tank casts doubt on its "through a nozzle" answer as well,
        # and meters above the fuel their tank held cannot prove what was pumped.
        sold_least = max(believed - claims[product] - (unmetered_use[product] if 'tank' in broken else ZERO), ZERO)
        raw_available = not reasons and all(t['raw_difference'] is not None for t in group) if pilot else valid
        products.append({'product': product, 'tanks': [t['tank'] for t in group], 'status': 'available' if valid else 'unavailable',
                         'raw_shortages': sum((-t['raw_difference'] for t in group if t['raw_difference'] < ZERO), ZERO) if raw_available else None,
                         'raw_excesses': sum((t['raw_difference'] for t in group if t['raw_difference'] > ZERO), ZERO) if raw_available else None,
                         'adjusted_shortages': sum((t['adjusted_shortage'] for t in group if t['adjusted_shortage'] > ZERO), ZERO) if valid else None,
                         'adjusted_excesses': sum((-t['adjusted_shortage'] for t in group if t['adjusted_shortage'] < ZERO), ZERO) if valid else None,
                         **{key: sum((t[key] for t in group), ZERO) if valid else None
                            for key in ('opening', 'closing', 'delivered', 'tank_movement', 'pump_movement',
                                        'sales_related_tank_volume', 'calibration_volume',
                                        'expected_sales_volume', 'non_sales_consumed', 'returned')},
                         'chargeable_pump_volume': sum((t['chargeable_pump_volume'] for t in group), ZERO) if pump_side else None,
                         'pumped_above_stock': {'claimed': loose, 'moved': most_fuel} if loose_above else None, 'reading_impossible': meter_impossible,
                         'chargeable_pump_volume_at_least': sold_least if broken or meter_impossible or not pump_side else None})
    if not tanks: reasons.append('No applicable tank readings are available.')
    complete = not reasons and bool(tanks) and all(t['status'] == 'available' for t in tanks) and all(n['status'] == 'available' for n in nozzles)
    station_totals = {key: sum((p[key] for p in products), ZERO) if complete else None
                      for key in ('raw_shortages', 'raw_excesses', 'adjusted_shortages', 'adjusted_excesses', 'opening', 'closing',
                                  'delivered', 'tank_movement', 'pump_movement', 'sales_related_tank_volume',
                                  'chargeable_pump_volume', 'calibration_volume', 'expected_sales_volume', 'non_sales_consumed', 'returned')}
    if pilot:
        for key in ('raw_shortages', 'raw_excesses'):
            values = [product[key] for product in products]
            station_totals[key] = sum(values, ZERO) if values and all(value is not None for value in values) else None
    incomplete = [{'code': 'deliveries', 'category': 'deliveries', 'amount': None, 'fact_ids': [],
                   'message': 'No answer was recorded for fuel deliveries, so the tank figures assume there were none.'}
                  for _ in unanswered_categories(revision)]
    return serial({'status': 'available' if complete else 'incomplete', 'payload_version': PAYLOAD_VERSION, 'totals_complete': complete, 'raw_difference_basis': RAW_BASIS, 'reasons': reasons, 'incomplete': incomplete, 'station_totals': station_totals,
                   'nozzles': nozzles, 'pumps': pumps, 'tank_groups': tanks, 'products': products, 'deliveries': deliveries,
                   'movements_on_unused_tanks': stray,
                   'equipment_snapshot': revision.equipment_snapshot_id, 'equipment_resolution': revision.equipment_resolution_id})


@transaction.atomic
def _calculate_day(station, day, actor, *, replace_outdated=False, publishing=False):
    station = lock_station_for_actor(station, actor, publishing=publishing)
    require_open(station, day)
    revision = official_revisions(station).filter(stage='operational', day__trading_date=day).select_related('day__station', 'equipment_snapshot', 'equipment_resolution').first()
    if not revision:
        raise ValueError('No reviewed official operational submission exists for this date.')
    previous = PhysicalCalculation.objects.filter(station=station, trading_date=day, current=True).first()
    if replace_outdated and not (previous and previous.revision_id == revision.id and is_outdated(previous.payload)):
        raise ValueError('The current result is not outdated.')
    if previous and previous.revision_id == revision.id and not replace_outdated:
        from .recalculation_obligations import record_attempt
        record_attempt(station, day, 'physical', actor, result=previous, publishing=publishing)
        return previous, False
    payload = calculate(revision)
    if replace_outdated:
        # The facts are unchanged, so no other day depends on this replacement.
        from ..models import FinancialCalculation
        for model in (PhysicalCalculation, FinancialCalculation):
            model.objects.filter(station=station, trading_date=day, current=True).update(
                current=False, invalidated_at=timezone.now(), invalidation_reason=REPLACED_BY_CURRENT_CHECKS)
    else:
        if previous:
            invalidate(station, day, 'Replaced by a new physical calculation.')
        from .financial import invalidate as invalidate_financial
        invalidate_financial(station, day, 'Physical calculation changed.')
    result = PhysicalCalculation.objects.create(station=station, revision=revision, trading_date=day,
        calculated_by=actor, status=payload['status'], payload=payload)
    from .recalculation_obligations import record_attempt
    record_attempt(station, day, 'physical', actor, result=result, publishing=publishing)
    return result, True


def calculate_day(station, day, actor, *, replace_outdated=False, publishing=False):
    try:
        return _calculate_day(station, day, actor, replace_outdated=replace_outdated, publishing=publishing)
    except (Http404, ClosedAccountingMonth):
        raise
    except Exception:
        import logging
        try:
            from .recalculation_obligations import record_attempt
            record_attempt(station, day, 'physical', actor, failure='Physical calculation failed; retry later.', publishing=publishing)
        except (Http404, ClosedAccountingMonth):
            raise
        except Exception:
            logging.getLogger(__name__).exception('Unable to record physical calculation failure')
        raise
