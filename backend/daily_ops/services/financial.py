"""Versioned financial reconciliation; input facts are never changed here."""
from collections import defaultdict
from decimal import Decimal
from django.db import transaction
from django.db.models import Min
from django.http import Http404
from django.utils import timezone
from ..models import FinancialAmbiguityResolution, FinancialCalculation, FinancialFieldVersion, PhysicalCalculation, ProductPrice, ProductSettings, ProductReconciliationSettings, Tank, Nozzle
from .calculations import resolve_price
from .physical import PAYLOAD_VERSION, serial
from .access import lock_station_for_actor
from .month_closure import ClosedAccountingMonth, require_open
from .stages import official_revisions
from .financial_facts import effective_facts
from .financial_fields import applicable_fields
from .price_history import price_changes
from .submission_answers import NAMES, unanswered_categories

ZERO = Decimal('0')
SALES = {'gross_cash_sales', 'pos_sales', 'sales_transfer', 'credit_sales'}
# Classifications whose named lines are checked for a blank.
NAMED_LINES = ('gross_cash_sales', 'pos_sales', 'sales_transfer', 'credit_sales', 'expense', 'actual_remaining_cash')
OTHER_CASH_MOVEMENTS = ('repayment', 'deposit', 'owner_drawing', 'imprest')


def incomplete_answers(revision, facts, unknown_expenses, unresolved):
    """What the submitted record leaves unknown, in the manager's own terms."""
    def entry(code, category, message, rows=()):
        return {'code': code, 'category': category, 'message': message,
                'amount': sum((f.amount for f in rows), ZERO) if rows else None, 'fact_ids': [f.id for f in rows]}
    found = []
    unattributed = [f for f in facts if f.classification in SALES and not f.product_type and f.amount]
    if unattributed:
        found.append(entry('product', None, 'The fuel is not known for some sales, so sales cannot be checked for each fuel.', unattributed))
    unpaid = [f for f in facts if f.id in unknown_expenses]
    if unpaid:
        found.append(entry('payment_method', 'expense', 'How some expenses were paid is not known, so the cash count cannot be checked.', unpaid))
    unclassified = [f for f in facts if f.id in unresolved and f.amount]
    if unclassified:
        found.append(entry('unresolved', 'other', 'Some money was recorded without saying whether it was a sale, an expense or something else.', unclassified))
    recorded = {f.classification for f in facts}
    for category in [name for name in ('gross_cash_sales', 'actual_remaining_cash') if name not in recorded] + unanswered_categories(revision):
        found.append(entry('category', category, f'No answer was recorded for {NAMES[category]}.'))
    return found


def blank_lines(station, day, revision, facts):
    """Named lines the manager was offered and left empty. A prompt to check, never a missing figure."""
    answered = {f.field_version.key for f in facts if f.field_version_id}
    first_seen = dict(FinancialFieldVersion.objects.filter(station=station).order_by().values_list('key').annotate(first=Min('created_at')))
    # Lines configured after submission were never shown, so they were not left blank.
    fields = applicable_fields(station, day, as_of=revision.submitted_at).filter(active=True, classification__in=NAMED_LINES)
    found = []
    for field in sorted(fields, key=lambda row: (NAMED_LINES.index(row.classification), row.name, row.id)):
        if field.key in answered or field.classification in revision.confirmed_none:
            continue
        name = NAMES[field.classification]
        unnamed = [f for f in facts if f.classification == field.classification and not f.field_version_id and f.amount]
        added_later = first_seen[field.key] > revision.created_at
        message = (f'{field.name} ({name}) was not filled in. It was added after this record was started, so it may not have been seen.' if added_later
                   else f'{field.name} ({name}) was left blank. Enter 0 if there was none.')
        if unnamed:
            message += f' ₦{sum((f.amount for f in unnamed), ZERO):,.2f} of {name} was recorded without a line name.'
        found.append({'code': 'blank_line', 'category': field.classification, 'message': message, 'amount': None,
                      'fact_ids': [f.id for f in unnamed], 'field_version': field.id, 'field_name': field.name, 'added_later': added_later})
    return found


def shortage_bounds(revision, facts, amounts, doubtful, rows, station_pump, pump_net, cash_difference):
    """Shortages that remain even if every uncertain amount is counted in the manager's favour.

    They assume meter readings, prices and the amounts recorded with a known kind are right.

    Each is null when the exact figure is known, when a needed answer is missing, or when
    no shortage is certain. One fuel's excess is never set against another's shortage.
    """
    types, unanswered = {f.classification for f in facts}, unanswered_categories(revision) if revision else []
    def certain(value):
        return value if value > ZERO else None
    sales_known = 'gross_cash_sales' in types and not any(kind in unanswered for kind in SALES)
    # A doubtful fact may turn out to be a sale; one already known to be something else may not.
    unsure = [f for f in facts if f.amount and (f.id in doubtful['unresolved'] or f.classification in SALES
                                                and (f.id in doubtful['lineage'] or not f.product_type))]
    for row in rows:
        product, bound = row['product'], None
        revenue = row['pump_revenue_at_least'] if row['pump_revenue_at_least'] is not None else row['pump_revenue']
        if row['pump_shortage'] is None and revenue is not None and sales_known:
            possible = sum((f.amount for f in unsure if f.id in doubtful['unresolved'] or f.product_type in ('', product)), ZERO)
            bound = certain(revenue - sum((amounts[product][kind] for kind in SALES), ZERO) - possible)
        row['pump_shortage_at_least'] = bound
        row['pump_shortage_at_least_exceeds_tolerance'] = bound > row['financial_tolerance'] if bound is not None and row['financial_tolerance'] is not None else None
    net = cash = sales_before = cash_before = None
    if pump_net is None and sales_known:
        if station_pump is None or any(row['pump_revenue_at_least'] is not None for row in rows):
            station_pump = sum((row['pump_revenue_at_least'] if row['pump_revenue_at_least'] is not None else row['pump_revenue'] or ZERO for row in rows), ZERO)
        recorded = sum((a[kind] for a in amounts.values() for kind in SALES), ZERO)
        # Sales without a fuel are already in `recorded`, so only the doubtful ones are added.
        net = certain(station_pump - recorded - sum((f.amount for f in unsure if f.id in doubtful['unresolved'] | doubtful['lineage']), ZERO))
        if net is None: sales_before = certain(station_pump - recorded)
    if cash_difference is None and {'gross_cash_sales', 'actual_remaining_cash'} <= types and 'expense' not in unanswered:
        gross, counted = (sum((a[kind] for a in amounts.values()), ZERO) for kind in ('gross_cash_sales', 'actual_remaining_cash'))
        paid = sum((f.amount for f in facts if f.id in doubtful['unresolved'] | doubtful['payment'] | doubtful['cash_expense']
                    or f.id in doubtful['lineage'] and f.classification == 'actual_remaining_cash'), ZERO)
        cash = certain(gross - doubtful['known_cash_expense'] - paid - counted)
        if cash is None: cash_before = certain(gross - doubtful['known_cash_expense'] - counted)
    # The last two are shortages that only an uncertain amount could explain.
    return net, cash, sales_before, cash_before


def station_finding(payload):
    """The station's net difference as (value, is it only a least), where no single fuel's figure already tells it."""
    rows, station = payload.get('products', []), payload.get('station', {})
    if any(row.get('pump_shortage') is not None or row.get('pump_shortage_at_least_exceeds_tolerance') for row in rows):
        return None
    if station.get('pump_net_discrepancy') is not None:
        value = Decimal(station['pump_net_discrepancy'])
        return (value, False) if value else None
    if station.get('pump_net_shortage_at_least') is None:
        return None
    # The same naira, already found to be within a fuel's own tolerance.
    covered = sum((Decimal(row['pump_shortage_at_least']) for row in rows if row.get('pump_shortage_at_least') is not None), ZERO)
    value = Decimal(station['pump_net_shortage_at_least'])
    return (value, True) if value > covered else None


def price_comparison(changes, rows, station_net):
    """Pump comparison for each later price change, at the submitted and the current price."""
    result, original_net = [], station_net
    by_product = {row['product']: row for row in rows}
    def compare(change, price_value):
        row = by_product.get(change['product'])
        volume = row['pump_volume'] if row else None
        revenue = volume * price_value if volume is not None and price_value is not None else None
        accounted = row['accounted_revenue'] if row else None
        return {'pump_revenue': revenue, 'pump_shortage': revenue - accounted if revenue is not None and accounted is not None else None}
    for change in changes:
        old, new = compare(change, change['old_price']), compare(change, change['new_price'])
        if original_net is not None and old['pump_revenue'] is not None and new['pump_revenue'] is not None:
            original_net += old['pump_revenue'] - new['pump_revenue']
        else:
            original_net = None
        result.append({**change, 'at_old_price': old, 'at_new_price': new})
    for item in result:
        # Station figures net every product; all changed prices are reversed together.
        item['at_old_price']['station_pump_net_discrepancy'] = original_net
        item['at_new_price']['station_pump_net_discrepancy'] = station_net
    return result


@transaction.atomic
def invalidate(station, day, reason):
    require_open(station, day, onward=True)
    from .recalculation_obligations import invalidate_obligations
    invalidate_obligations(station, day, 'financial', reason)
    FinancialCalculation.objects.filter(station=station, trading_date__gte=day, current=True).update(current=False, invalidated_at=timezone.now(), invalidation_reason=reason)


def price(station, product, kind, day):
    result = resolve_price(station, product, kind, day)
    legacy = None
    if result['price_id'] is None:
        legacy = ProductSettings.objects.filter(station=station, product_type=product, effective_from__lte=day).order_by('-effective_from', '-id').first()
    original = (legacy.selling_price if kind == 'selling' else legacy.landing_cost) if legacy else result['amount']
    return result['amount'], {'price_id': result['price_id'], 'legacy_settings_id': legacy.id if legacy else None, 'amount': result['amount'], 'original_value': original, 'invalid_legacy': result['invalid_legacy'], 'rejection_reason': 'Negative legacy price cannot be used.' if result['invalid_legacy'] else None}


def calculate(station, day, op, fin, physical):
    facts = list(fin.financial_facts.select_related('field_version').order_by('id')) if fin else []
    included = effective_facts(facts)
    ambiguous_facts = [f for f in included if f.lineage_ambiguous]
    amounts = defaultdict(lambda: defaultdict(lambda: ZERO))
    cash_expense = ZERO
    unknown_expense_methods = []
    unresolved = []
    invalid_facts = []
    fact_types = set()
    noncash_methods = {'pos', 'bank', 'bank_transfer', 'transfer', 'card', 'credit'}
    for f in included:
        if f.field_version_id and (f.field_version.station_id != station.id or f.classification != f.field_version.classification):
            unresolved.append(f.id); invalid_facts.append(f); continue
        fact_types.add(f.classification)
        if f.classification == 'other' and f.amount:
            unresolved.append(f.id)
        if f.classification == 'expense' and f.amount and f.payment_method.strip().lower() not in noncash_methods | {'cash'}:
            unknown_expense_methods.append(f.id)
        if f.lineage_ambiguous:
            continue
        amounts[f.product_type or ''][f.classification] += f.amount
        if f.classification == 'expense' and f.payment_method.strip().lower() == 'cash':
            cash_expense += f.amount
    gross_present = bool(fin and 'gross_cash_sales' in fact_types)
    actual_present = bool(fin and 'actual_remaining_cash' in fact_types)
    unknown_all = bool(unresolved)
    uncertain = ambiguous_facts + invalid_facts
    ambiguous_sales = [f for f in uncertain if f.classification in SALES]
    ambiguous_expenses = [f for f in uncertain if f.classification == 'expense']
    ambiguous_cash_expenses = [f for f in uncertain if f.classification == 'expense' and f.payment_method.strip().lower() not in noncash_methods]
    sales_complete = gross_present and not unknown_all and not ambiguous_sales
    expense_complete = bool(fin) and not unknown_all and not ambiguous_expenses
    cash_expenses_known = bool(fin) and not unknown_all and not ambiguous_cash_expenses and not unknown_expense_methods
    financial_complete = gross_present and actual_present and not ambiguous_facts and not invalid_facts
    shared = amounts['']
    unallocated_sales = sum((shared[k] for k in SALES), ZERO)
    physical_products = {p['product']: p for p in physical.payload.get('products', [])} if physical else {}
    config = (op.equipment_resolution or op.equipment_snapshot) if op else None
    tank_ids = set(config.tank_ids) if config else set()
    nozzle_ids = set(config.nozzle_ids) if config else set()
    tanks = list(Tank.objects.filter(station=station, id__in=tank_ids).values_list('id', 'product_type'))
    nozzles = list(Nozzle.objects.filter(pump__station=station, id__in=nozzle_ids).values_list('id', 'pump__product_type'))
    source_products = {product for _, product in tanks + nozzles}
    if op:
        source_products.update(op.readings.filter(tank__isnull=False).values_list('tank__product_type', flat=True))
        source_products.update(op.readings.filter(nozzle__isnull=False).values_list('nozzle__pump__product_type', flat=True))
    coverage_known = bool(config) and len(tanks) == len(tank_ids) and len(nozzles) == len(nozzle_ids)
    physical_complete = bool(physical and physical.payload.get('totals_complete') and coverage_known and source_products <= set(physical_products))
    products = sorted(set(physical_products) | source_products | {f.product_type for f in included if f.product_type})
    rows = []
    for product in products:
        p = physical_products.get(product)
        valid_physical = bool(p and p['status'] == 'available')
        selling, selling_source = price(station, product, 'selling', day)
        landing, landing_source = price(station, product, 'landing', day)
        settings = ProductReconciliationSettings.objects.filter(station=station, product_type=product, effective_from__lte=day).order_by('-effective_from', '-id').first()
        reasons = []
        if not fin: reasons.append('Financial submission is missing.')
        elif any((f.classification in SALES and (not f.product_type or f.product_type == product)) or
                 (f.classification == 'expense' and f.product_type == product) or (f.classification == 'other' and f.amount)
                 for f in ambiguous_facts): reasons.append('Product financial facts have unresolved lineage.')
        elif not gross_present or not actual_present or invalid_facts: reasons.append('Required or valid financial facts are missing.')
        if not valid_physical: reasons.append('Official physical calculation is missing or incomplete.')
        if selling is None: reasons.append('Selling price is unavailable.')
        if landing is None: reasons.append('Landing cost is unavailable.')
        if not settings: reasons.append('Product financial tolerance is unavailable.')
        if unallocated_sales: reasons.append('Sales without product attribution cannot be allocated.')
        if unresolved: reasons.append('Financial facts have unresolved or inconsistent classifications.')
        vol = lambda k: Decimal(p[k]) if valid_physical and p.get(k) is not None else None
        expected_vol, sales_vol, consumed = (vol(k) for k in ('expected_sales_volume', 'sales_related_tank_volume', 'non_sales_consumed'))
        expected = expected_vol * selling if expected_vol is not None and selling is not None else None
        # What the pumps sold rests on nozzle readings, so a doubtful tank side does not remove it.
        pump_vol, pump_vol_least = (Decimal(p[k]) if p and p.get(k) is not None else None for k in ('chargeable_pump_volume', 'chargeable_pump_volume_at_least'))
        pump = pump_vol * selling if pump_vol is not None and selling is not None else None
        pump_least = pump_vol_least * selling if pump_vol_least is not None and selling is not None else None
        fuel = sales_vol * landing if sales_vol is not None and landing is not None else None
        non_sales = consumed * landing if consumed is not None and landing is not None else None
        product_sales_uncertain = any(not f.product_type or f.product_type == product for f in ambiguous_sales)
        product_expense_uncertain = any(f.product_type == product for f in ambiguous_expenses)
        accounted = sum((amounts[product][k] for k in SALES), ZERO) if gross_present and not unknown_all and not unallocated_sales and not product_sales_uncertain else None
        op_exp = amounts[product]['expense'] if fin and not unknown_all and not product_expense_uncertain else None
        gross_e = expected-fuel if expected is not None and fuel is not None else None
        gross_p = pump-fuel if pump is not None and fuel is not None else None
        expenses = op_exp+non_sales if op_exp is not None and non_sales is not None and not unresolved else None
        diff_e = expected-accounted if expected is not None and accounted is not None else None
        diff_p = pump-accounted if pump is not None and accounted is not None else None
        tolerance = (Decimal(1000) if station.operational_cutover and day >= station.operational_cutover
                     else settings.financial_tolerance if settings else None)
        rows.append({'product':product, 'reading_impossible':bool(p and p.get('reading_impossible')), 'pump_volume':pump_vol, 'status':'available' if not reasons else 'partial', 'reasons':reasons,
          'selling_price':selling_source, 'landing_cost':landing_source, 'settings_id':settings.id if settings else None, 'financial_tolerance':tolerance,
          'expected_revenue':expected, 'pump_revenue':pump, 'pump_revenue_at_least':pump_least, 'accounted_revenue':accounted,
          'expected_shortage':diff_e, 'pump_shortage':diff_p,
          'expected_within_tolerance':abs(diff_e)<=tolerance if diff_e is not None and tolerance is not None else None,
          'pump_within_tolerance':abs(diff_p)<=tolerance if diff_p is not None and tolerance is not None else None,
          'sales_fuel_cost':fuel, 'non_sales_fuel_expense':non_sales, 'operating_expenses':op_exp,
          'expected_gross_profit':gross_e, 'pump_gross_profit':gross_p,
          'expected_net_before_shared':gross_e-expenses if gross_e is not None and expenses is not None else None,
          'pump_net_before_shared':gross_p-expenses if gross_p is not None and expenses is not None else None})
    gross_cash = sum((a['gross_cash_sales'] for a in amounts.values()), ZERO) if 'gross_cash_sales' in fact_types and not any(f.classification == 'gross_cash_sales' for f in ambiguous_facts) else None
    actual_cash = sum((a['actual_remaining_cash'] for a in amounts.values()), ZERO) if 'actual_remaining_cash' in fact_types and not any(f.classification == 'actual_remaining_cash' for f in ambiguous_facts) else None
    expected_cash = gross_cash-cash_expense if cash_expenses_known and gross_cash is not None else None
    pump_complete = bool(physical and coverage_known and source_products <= set(physical_products))
    def total(key):
        return sum((r[key] for r in rows), ZERO) if (pump_complete if key == 'pump_revenue' else physical_complete) and rows and all(r[key] is not None for r in rows) else None
    def subtotal(key):
        values = [r[key] for r in rows if r[key] is not None]
        return sum(values, ZERO) if values else None
    station_expected, station_pump = total('expected_revenue'), total('pump_revenue')
    accounted = sum((sum((a[k] for k in SALES), ZERO) for a in amounts.values()), ZERO) if sales_complete else None
    expenses = sum((a['expense'] for a in amounts.values()), ZERO) if expense_complete else None
    non_sales_total = total('non_sales_fuel_expense')
    total_expenses = expenses+non_sales_total if expenses is not None and non_sales_total is not None and not unresolved else None
    gross_e, gross_p = total('expected_gross_profit'), total('pump_gross_profit')
    reasons = []
    if not op: reasons.append('Operational submission is missing.')
    if not fin: reasons.append('Financial submission is missing.')
    elif ambiguous_facts: reasons.append('Migrated draft facts have unresolved lineage; financial totals require review.')
    elif not financial_complete: reasons.append('Required or valid financial facts are missing.')
    if not physical: reasons.append('Current physical calculation is missing.')
    elif not physical_complete: reasons.append('Physical product coverage or station totals are incomplete.')
    if unresolved: reasons.append('Financial facts have unresolved or inconsistent classifications.')
    if unknown_expense_methods: reasons.append('Expense payment method is missing or unrecognised; cash reconciliation is unavailable.')
    complete = bool(rows) and not reasons and all(not r['reasons'] for r in rows)
    expected_assessments = [r['expected_within_tolerance'] for r in rows]
    pump_assessments = [r['pump_within_tolerance'] for r in rows]
    def anomaly(assessments, covered=physical_complete):
        if any(value is False for value in assessments): return True
        if not covered or not assessments or any(value is None for value in assessments): return None
        return False
    def direction(key, sign):
        return sum((max(sign * r[key], ZERO) for r in rows), ZERO) if (pump_complete if key == 'pump_shortage' else physical_complete) and rows and all(r[key] is not None for r in rows) else None
    station_net = station_pump-accounted if station_pump is not None and accounted is not None else None
    # With any sale unattributed there is no product comparison, only the station's net figure (R17).
    comparison_level = ('product' if any(r['accounted_revenue'] is not None for r in rows)
                        else 'station' if accounted is not None and unallocated_sales else None)
    uncertain_kinds = {f.classification for f in uncertain}
    other_cash = {kind: None if kind in uncertain_kinds else sum((a[kind] for a in amounts.values()), ZERO)
                  for kind in OTHER_CASH_MOVEMENTS if kind in fact_types | uncertain_kinds}
    cash_difference = expected_cash-actual_cash if expected_cash is not None and actual_cash is not None else None
    net_bound, cash_bound, sales_before, cash_before = shortage_bounds(fin, included, amounts, {
        'unresolved': set(unresolved), 'payment': set(unknown_expense_methods), 'lineage': {f.id for f in ambiguous_facts},
        'cash_expense': {f.id for f in ambiguous_cash_expenses}, 'known_cash_expense': cash_expense},
        rows, station_pump, station_net, cash_difference)
    return serial({'status':'available' if complete else 'partial', 'payload_version':PAYLOAD_VERSION, 'reasons':reasons, 'products':rows,
      'incomplete':incomplete_answers(fin, included, unknown_expense_methods, unresolved) + blank_lines(station, day, fin, included) if fin else [],
      'price_changes_after_submission':price_comparison(price_changes(station, day), rows, station_net) if fin else [],
      'coverage':{'known':coverage_known, 'physical_complete':physical_complete, 'applicable_products':sorted(source_products)},
      'known_product_subtotals':{key:subtotal(key) for key in ('expected_revenue','pump_revenue','sales_fuel_cost','non_sales_fuel_expense','expected_gross_profit','pump_gross_profit')},
      'facts':[{'id':f.id,'source_fact':f.source_fact_id,'lineage_ambiguous':f.lineage_ambiguous,'source_link_untrusted':f.source_link_untrusted,'financial_effect':f.financial_effect,'classification':f.classification,'field_version':f.field_version_id,'field_name':f.field_version.name if f.field_version_id else None,'product':f.product_type,'product_unknown':f.product_unknown,'amount':f.amount} for f in facts],
      'ambiguous_lineage_fact_ids':[f.id for f in ambiguous_facts],
      'unresolved_fact_ids':unresolved, 'shared_operating_expenses':shared['expense'] if fin and not unknown_all and not any(not f.product_type for f in ambiguous_expenses) else None,
      'unallocated_sales':unallocated_sales if gross_present and not unknown_all and not any(not f.product_type for f in ambiguous_sales) else None,
      'known_financial_subtotals':{'accounted_revenue':sum((sum((a[k] for k in SALES), ZERO) for a in amounts.values()), ZERO) if fin else None, 'operating_expenses':sum((a['expense'] for a in amounts.values()), ZERO) if fin else None, 'cash_paid_expenses':cash_expense if fin else None},
      'cash':{'gross_cash_sales':gross_cash,'cash_paid_expenses':cash_expense if cash_expenses_known else None,'actual_remaining_cash':actual_cash,'expected_remaining_cash':expected_cash,'cash_discrepancy':cash_difference,'cash_shortage_at_least':cash_bound,'cash_shortage_before_uncertain':cash_before,'expected_bank_deposit':expected_cash if expected_cash is None or expected_cash >= ZERO else None,'other_cash_movements':other_cash,'unknown_payment_method_fact_ids':unknown_expense_methods},
      'station':{'reading_impossible':any(r['reading_impossible'] for r in rows),'expected_revenue':station_expected,'pump_revenue':station_pump,'accounted_revenue':accounted,'sales_comparison_level':comparison_level,
        'expected_net_discrepancy':station_expected-accounted if station_expected is not None and accounted is not None else None,
        'pump_net_discrepancy':station_net, 'pump_net_shortage_at_least':net_bound, 'pump_net_shortage_before_uncertain':sales_before,
        'expected_shortages':direction('expected_shortage', 1), 'expected_excesses':direction('expected_shortage', -1),
        'pump_shortages':direction('pump_shortage', 1), 'pump_excesses':direction('pump_shortage', -1),
        'expected_anomaly':anomaly(expected_assessments), 'pump_anomaly':anomaly(pump_assessments, pump_complete),
        'sales_fuel_cost':total('sales_fuel_cost'),'non_sales_fuel_expense':non_sales_total,'operating_expenses':expenses,'total_expenses':total_expenses,
        'expected_gross_profit':gross_e,'pump_gross_profit':gross_p,'expected_net_profit':gross_e-total_expenses if gross_e is not None and total_expenses is not None else None,'pump_net_profit':gross_p-total_expenses if gross_p is not None and total_expenses is not None else None}})


@transaction.atomic
def _calculate_day(station, day, actor, *, publishing=False):
    station = lock_station_for_actor(station, actor, publishing=publishing)
    require_open(station, day)
    revisions = official_revisions(station).filter(day__trading_date=day)
    op = revisions.filter(stage='operational').first()
    fin = revisions.filter(stage='financial').first()
    if not op and not fin: raise ValueError('No reviewed official submission exists for this date.')
    physical = PhysicalCalculation.objects.filter(station=station, trading_date=day, revision=op, current=True).first() if op else None
    previous = FinancialCalculation.objects.filter(station=station, trading_date=day, current=True).first()
    if previous and previous.operational_revision_id == (op.id if op else None) and previous.financial_revision_id == (fin.id if fin else None) and previous.physical_calculation_id == (physical.id if physical else None):
        from .financial_impact import attach_matching_impact
        attach_matching_impact(previous)
        from .recalculation_obligations import record_attempt
        record_attempt(station, day, 'financial', actor, result=previous, publishing=publishing)
        return previous, False
    payload = calculate(station, day, op, fin, physical)
    if previous: invalidate(station, day, 'Superseded by new financial calculation.')
    result = FinancialCalculation.objects.create(station=station, trading_date=day, operational_revision=op, financial_revision=fin, physical_calculation=physical, calculated_by=actor, status=payload['status'], payload=payload)
    from .financial_impact import attach_matching_impact
    attach_matching_impact(result)
    from .recalculation_obligations import record_attempt
    record_attempt(station, day, 'financial', actor, result=result, publishing=publishing)
    return result, True


def calculate_day(station, day, actor, *, publishing=False):
    try:
        return _calculate_day(station, day, actor, publishing=publishing)
    except (Http404, ClosedAccountingMonth):
        raise
    except Exception:
        import logging
        try:
            from .recalculation_obligations import record_attempt
            record_attempt(station, day, 'financial', actor, failure='Financial calculation failed; retry later.', publishing=publishing)
        except (Http404, ClosedAccountingMonth):
            raise
        except Exception:
            logging.getLogger(__name__).exception('Unable to record financial calculation failure')
        raise
