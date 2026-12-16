"""Explicit owner interpretations for versioned historical calculations."""
from decimal import Decimal, InvalidOperation

ALLOWED_FIELDS = {
    'opening litres', 'closing litres', 'raw pump litres', 'received litres', 'non-sales litres', 'returned litres', 'non-sales pump litres',
    'chargeable pump litres', 'gross cash sales', 'pos sales', 'sales transfers', 'credit sales',
    'cash paid expenses', 'operating expenses', 'actual remaining cash', 'observed bank deposits',
}


def reviewed_values(items, keys):
    result = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('Each review decision must be an object.')
        try:
            key = item['date'], item['product']
            field = item['field']
            value = Decimal(str(item['value']))
            evidence = item['evidence']
        except (KeyError, InvalidOperation, TypeError) as exc:
            raise ValueError('Review decisions require date, product, field, decimal value and evidence.') from exc
        if (key not in keys or field not in ALLOWED_FIELDS or not value.is_finite()
                or value < 0 or value > Decimal('9999999999999999') or value.as_tuple().exponent < -6
                or not isinstance(evidence, str) or not evidence.strip()):
            raise ValueError('Review decision is outside scope or lacks valid value or evidence.')
        decisions = result.setdefault(key, {})
        if field in decisions:
            raise ValueError(f'Duplicate review decision for {key} {field}.')
        decisions[field] = {'value': str(value), 'evidence': evidence.strip()}
    return result


def reviewed_inputs(inputs, decisions):
    def value(key):
        decision = decisions.get(key)
        return Decimal(decision['value']) if decision else None

    return {
        'opening': value('opening litres') if value('opening litres') is not None else inputs['opening'],
        'closing': value('closing litres') if value('closing litres') is not None else inputs['closing'],
        'received': value('received litres') if value('received litres') is not None else inputs['added stock'],
        'raw_pump': value('raw pump litres') if value('raw pump litres') is not None else inputs['pump sales'],
        'non_sales': value('non-sales litres'), 'returned': value('returned litres'),
        'non_sales_pump': value('non-sales pump litres'), 'chargeable': value('chargeable pump litres'),
        'gross_cash': value('gross cash sales'), 'pos': value('pos sales'), 'transfers': value('sales transfers'),
        'credit': value('credit sales'), 'cash_expenses': value('cash paid expenses'),
        'expenses': value('operating expenses'), 'actual_cash': value('actual remaining cash'),
        'bank': value('observed bank deposits'),
    }


def reviewed_chargeable_volume(reviewed):
    from .calculations import chargeable_pump_volume

    raw, returned, through, override = (reviewed[k] for k in ('raw_pump', 'returned', 'non_sales_pump', 'chargeable'))
    known_deductions = sum(value for value in (returned, through) if value is not None)
    if raw is not None and override is not None and override + known_deductions > raw:
        raise ValueError('Reviewed chargeable volume exceeds raw pump volume after known deductions.')
    if raw is None or returned is None or through is None:
        return override
    calculated = chargeable_pump_volume(raw, returned, through)
    if override is not None and calculated != override:
        raise ValueError('Reviewed chargeable volume conflicts with documented pump deductions.')
    return calculated
