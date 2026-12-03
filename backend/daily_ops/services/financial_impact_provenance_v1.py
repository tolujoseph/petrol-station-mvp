"""Version 1 frozen-impact certification rules; also used by data migrations.

Keep this module stable: historical migration 0045 depends on these rules.
"""
from django.core.exceptions import ObjectDoesNotExist


def validate_impact(record, calculation=None):
    """Validate frozen provenance and, if supplied, its associated calculation."""
    snapshot = record.impact_snapshot
    if not isinstance(snapshot, dict) or snapshot.get('version') != 1 or snapshot.get('financial_revision') != record.revision_id:
        return False
    payload = snapshot.get('payload')
    if not isinstance(payload, dict) or payload.get('status') not in ('available', 'partial'):
        return False
    if (not isinstance(payload.get('facts'), list) or not isinstance(payload.get('products'), list)
            or not isinstance(payload.get('station'), dict) or not isinstance(payload.get('cash'), dict)
            or not isinstance(payload.get('reasons'), list)):
        return False
    try:
        revision = record.revision
        day = revision.day.trading_date
        if revision.day.station_id != record.station_id or revision.stage != 'financial' or revision.status != 'submitted':
            return False
        op = record.impact_operational_revision
        physical = record.impact_physical_calculation
        if op and (op.day.station_id != record.station_id or op.day.trading_date != day or op.stage != 'operational' or op.status != 'submitted'):
            return False
        if physical and (not op or physical.station_id != record.station_id or physical.trading_date != day or physical.revision_id != op.id):
            return False
        reasons = payload['reasons']
        if not all(isinstance(reason, str) for reason in reasons):
            return False
        if not op and 'Operational submission is missing.' not in reasons:
            return False
        if not physical and 'Current physical calculation is missing.' not in reasons:
            return False
        if payload['status'] == 'available' and (not op or not physical or physical.status != 'available' or reasons):
            return False
        if not all(isinstance(product, dict) and product.get('status') in ('available', 'partial') and isinstance(product.get('reasons'), list) for product in payload['products']):
            return False
        if payload['status'] == 'available' and (not payload['products'] or any(p['status'] != 'available' or p['reasons'] for p in payload['products'])):
            return False
        expected = {f.id: (str(f.amount), f.classification, f.product_type, f.field_version_id, f.source_fact_id, f.financial_effect)
                    for f in revision.financial_facts.all()}
        captured = {f['id']: (f['amount'], f['classification'], f['product'], f['field_version'], f['source_fact'], f['financial_effect']) for f in payload['facts']}
        if len(captured) != len(payload['facts']) or captured != expected:
            return False
        if calculation is not None and (calculation.payload != payload or calculation.status != payload['status']
                or calculation.station_id != record.station_id or calculation.trading_date != day
                or calculation.financial_revision_id != record.revision_id
                or calculation.operational_revision_id != record.impact_operational_revision_id
                or calculation.physical_calculation_id != record.impact_physical_calculation_id):
            return False
    except (ObjectDoesNotExist, KeyError, TypeError, ValueError):
        return False
    return True
