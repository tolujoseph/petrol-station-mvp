"""Answers a manager must give before a record becomes official.

Drafts may leave answers blank. "Not sure" and "none" are both valid answers; a
blank is not. A recorded zero needs no further detail. Nothing here changes or infers a recorded amount.
"""
from rest_framework.exceptions import APIException, ValidationError
from .financial_facts import effective_facts

PRODUCT_REQUIRED = ('gross_cash_sales', 'pos_sales', 'sales_transfer', 'credit_sales')
ANSWER_REQUIRED = {'operational': ('deliveries',), 'financial': ('pos_sales', 'sales_transfer', 'credit_sales', 'expense')}
# Generator, vehicle and calibration use name their own reason.
REASON_REQUIRED = ('return', 'other')
CONFIRMABLE = {'operational': ('deliveries',),
               'financial': ('pos_sales', 'sales_transfer', 'credit_sales', 'repayment', 'expense')}
NAMES = {'deliveries': 'fuel deliveries', 'gross_cash_sales': 'cash sales', 'actual_remaining_cash': 'counted cash',
         'pos_sales': 'POS sales', 'sales_transfer': 'transfer sales', 'credit_sales': 'credit sales',
         'repayment': 'credit repayments', 'expense': 'expenses'}


class MissingAnswers(APIException):
    status_code = 400
    default_code = 'missing_answers'

    def __init__(self, missing):
        # Assigned directly: DRF would turn fact IDs and nulls into strings.
        self.detail = {'detail': 'Some answers are missing.', 'missing_answers': missing}


class MeterBelowOpening(APIException):
    status_code = 400
    default_code = 'meter_below_opening'

    def __init__(self, readings):
        self.detail = {'detail': ' '.join(row['message'] for row in readings), 'meters_below_opening': readings}


def reject_backwards_meters(readings):
    """A nozzle meter only counts up, so a lower closing is a misreading or another meter (R09)."""
    found = []
    for row in readings:
        if row.nozzle_id and row.opening is not None and row.closing < row.opening:
            pump, nozzle = row.nozzle.pump.label, row.nozzle.label
            found.append({'reading': row.id, 'nozzle': row.nozzle_id, 'pump': row.nozzle.pump_id,
                          'opening': str(row.opening), 'closing': str(row.closing),
                          'message': f'Pump {pump}, nozzle {nozzle}: the closing meter reading {row.closing:,.2f} is lower than the opening reading '
                                     f'{row.opening:,.2f}. Check the reading. If the opening is wrong or the meter was replaced, tell the owner.'})
    if found:
        raise MeterBelowOpening(found)


def validate_confirmed_none(stage, keys):
    """Return the confirmed categories in a stable order, rejecting foreign keys."""
    allowed = CONFIRMABLE[stage]
    unknown = sorted(set(keys) - set(allowed))
    if unknown:
        raise ValidationError({'confirmed_none': f'Not a {stage} category: ' + ', '.join(unknown)})
    return [key for key in allowed if key in keys]


def recorded_categories(revision):
    if revision.stage == 'operational':
        return {'deliveries'} if revision.deliveries.exists() else set()
    return {fact.classification for fact in effective_facts(revision.financial_facts.all())}


def reject_contradictions(revision):
    """A category cannot be both recorded and confirmed as not having happened."""
    both = [key for key in validate_confirmed_none(revision.stage, revision.confirmed_none)
            if key in recorded_categories(revision)]
    if both:
        raise ValidationError({'confirmed_none': 'Amounts are recorded for: ' + ', '.join(NAMES[key] for key in both)
                               + '. Remove them or remove the "none" answer.'})
    if revision.stage == 'financial' and any(
            fact.product_unknown and fact.product_type for fact in revision.financial_facts.all()):
        raise ValidationError({'financial_facts': 'Choose a fuel or Not sure, not both.'})


def missing_answers(revision):
    missing = []
    if revision.stage == 'operational':
        for row in revision.movements.filter(kind__in=REASON_REQUIRED, quantity__gt=0).order_by('id'):
            if not row.description.strip():
                what = 'why this fuel was returned' if row.kind == 'return' else 'what this fuel was used for'
                missing.append({'code': 'movement_reason', 'category': 'movements', 'fact': None, 'movement': row.pk,
                                'message': f'Say {what}.'})
    if revision.stage == 'financial':
        for fact in effective_facts(revision.financial_facts.order_by('id')):
            name = NAMES.get(fact.classification)
            if fact.classification in PRODUCT_REQUIRED and fact.amount and not fact.product_type and not fact.product_unknown:
                missing.append({'code': 'product', 'category': fact.classification, 'fact': fact.pk,
                                'message': f'Choose the fuel for {name}, or choose Not sure.'})
            if fact.classification == 'expense' and fact.amount and not fact.payment_method.strip():
                missing.append({'code': 'payment_method', 'category': 'expense', 'fact': fact.pk,
                                'message': 'Choose how this expense was paid, or choose Not sure.'})
            if not fact.amount or fact.field_version_id or fact.recipient.strip():
                continue
            if fact.classification == 'credit_sales':
                missing.append({'code': 'customer', 'category': 'credit_sales', 'fact': fact.pk,
                                'message': 'Enter the customer who took this credit.'})
            if fact.classification == 'expense' and not fact.description.strip():
                missing.append({'code': 'description', 'category': 'expense', 'fact': fact.pk,
                                'message': 'Say what this expense was for.'})
    for category in unanswered_categories(revision):
        missing.append({'code': 'deliveries' if category == 'deliveries' else 'category', 'category': category,
                        'fact': None, 'message': f'Enter the {NAMES[category]}, or confirm there were none.'})
    return missing


def unanswered_categories(revision):
    answered = recorded_categories(revision) | set(revision.confirmed_none)
    return [category for category in ANSWER_REQUIRED[revision.stage] if category not in answered]


def require_answers(revision):
    reject_contradictions(revision)
    if missing := missing_answers(revision):
        raise MissingAnswers(missing)
