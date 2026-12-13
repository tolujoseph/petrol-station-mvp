import hashlib
import json
import re
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from django.db import transaction
from django.http import Http404

from daily_ops.models import (
    DailyEntry, HistoricalAttemptEvent, HistoricalImport, HistoricalProductVersion, HistoricalSourceCell, HistoricalWorkbook,
    ProductPrice, ProductReconciliationSettings, StageRevision,
)
from .access import lock_station_for_actor
from .calculations import calibration_volume, calculate_expected_revenue, calculate_fuel_cost, resolve_price
from .historical_review import reviewed_chargeable_volume, reviewed_inputs, reviewed_values
from .historical_source import METRICS, PRODUCTS, read_workbook

MAPPING_VERSION = 3
FACTS = ('opening', 'added stock', 'closing', 'pump sales', 'pump price', 'landing cost')


def digest(value):
    return hashlib.sha256(json.dumps(value, default=str, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def aggregate_terms(cell):
    if not cell or cell.get('field') not in ('closing', 'pump sales', 'expense') or not cell.get('formula'):
        return None
    expression = cell['formula'].get('resolved') or cell['formula'].get('text') or ''
    literal = r'[0-9]{1,14}(?:\.[0-9]{1,6})?'
    if len(expression) <= 256 and re.fullmatch(rf'\s*{literal}(?:\s*\+\s*{literal})+\s*', expression):
        return [Decimal(term.strip()) for term in expression.split('+')]
    return None


def number(cell):
    if not cell or cell['type'] != 'n':
        return None
    try:
        value = Decimal(cell['value'])
        if not value.is_finite() or value < 0:
            return None
        if cell['formula']:
            terms = aggregate_terms(cell)
            if terms is None or sum(terms) != value:
                return None
        return value
    except (InvalidOperation, TypeError):
        return None


def product_result(station, day, product, rows, prior, conflict, decisions=None, companion=()):
    inputs = {field: number(rows.get(field)) for field in FACTS}
    opening, received, closing, pump, workbook_price, workbook_cost = inputs.values()
    findings = []
    if conflict:
        findings.append({'category': 'Source inconsistency', 'reason': 'Ordinary stage or legacy entry exists for this date.'})
    if prior is not None and opening is not None and prior != opening:
        findings.append({'category': 'Source inconsistency', 'reason': 'Opening differs from preceding recorded closing.',
                         'prior_closing': str(prior), 'opening': str(opening)})
    metrics = {}

    def metric(key, basis, value, dependencies=(), manager_field=None):
        manager = rows.get(manager_field)
        comparable = None
        if manager and manager['type'] == 'n' and manager['value'] is not None:
            comparable = Decimal(manager['value'])
        metrics[key] = {
            'basis': basis, 'value': str(value) if value is not None else None,
            'missing': list(dependencies) if value is None else [],
            'manager_cell': manager['coordinate'] if manager else None,
            'manager_value': manager['value'] if manager else None,
            'difference': str(value - comparable) if value is not None and comparable is not None else None,
        }
        if metrics[key]['difference'] is not None and value != comparable:
            findings.append({'category': 'Confirmed arithmetic or formula discrepancy',
                             'reason': f'{key} differs from manager {manager_field}.', 'cell': manager['coordinate']})

    stock_missing = [k for k in FACTS[:3] if inputs[k] is None]
    if all(value is None for value in (opening, received, closing, pump)):
        findings.append({'category': 'Missing information', 'reason': 'No recorded stock or pump volume inputs.'})
    for key in ('transfer', 'return to tank'):
        amount = number(rows.get(key))
        if amount:
            findings.append({'category': 'Ambiguous classification', 'reason': f'Confirm meaning and coverage of {key}.',
                             'cell': rows[key]['coordinate']})
    stock = None if stock_missing else opening + received - closing
    if stock is not None and stock < 0:
        stock_missing = ['recorded movement is negative']
        stock = None
    metric('raw_stock_movement', 'reported_input_arithmetic', stock, stock_missing, 'tank sales')
    metric('reported_pump_volume', 'recorded', pump, ['pump sales'])
    metric('raw_pump_minus_stock', 'reported_input_arithmetic', pump - stock if None not in (pump, stock) else None,
           [*stock_missing, *(['pump sales'] if pump is None else [])])
    metric('reported_price_pump_revenue', 'reported_input_arithmetic',
           calculate_expected_revenue(pump, workbook_price) if None not in (pump, workbook_price) else None,
           [field for field in ('pump sales', 'pump price') if inputs[field] is None], 'gross sales')
    metric('reported_landing_stock_cost', 'reported_input_arithmetic',
           calculate_fuel_cost(stock, workbook_cost) if None not in (stock, workbook_cost) else None,
           [*stock_missing, *(['landing cost'] if workbook_cost is None else [])], 'cost price')

    delivery_cell = rows.get('added stock')
    blank_delivery = bool(delivery_cell and delivery_cell['value'] is None and not delivery_cell['formula'])
    scenario_stock = stock
    if blank_delivery and opening is not None and closing is not None and opening >= closing:
        scenario_stock = opening - closing
    scenario_basis = 'conditional_workbook_prices_and_owner_rules'
    conditional_volume = (scenario_stock + calibration_volume(scenario_stock, Decimal('0.0425'))
                          if scenario_stock is not None else None)
    metric('stock_movement_blank_delivery_scenario', scenario_basis, scenario_stock,
           ['opening, closing and usable delivery input or workbook blank'], 'tank sales')
    metric('raw_pump_minus_stock_scenario', scenario_basis,
           pump - scenario_stock if None not in (pump, scenario_stock) else None, ['pump and stock volumes'])
    metric('expected_volume_if_no_non_sales_consumption', scenario_basis, conditional_volume, ['scenario stock movement'])
    scenario_cost = (calculate_fuel_cost(scenario_stock, workbook_cost)
                     if None not in (scenario_stock, workbook_cost) else None)
    metric('sales_cost_workbook_price_scenario', scenario_basis, scenario_cost, ['stock movement and reported landing price'])
    for kind, volume, key in (
        ('expected', conditional_volume, 'expected_revenue_if_no_non_sales_consumption'),
        ('pump', pump, 'pump_revenue_if_chargeable'),
    ):
        revenue = calculate_expected_revenue(volume, workbook_price) if None not in (volume, workbook_price) else None
        metric(key, scenario_basis, revenue, ['volume and reported selling price'])
        metric(f'{kind}_gross_profit_workbook_price_scenario', scenario_basis,
               revenue - scenario_cost if None not in (revenue, scenario_cost) else None,
               ['scenario revenue and sales cost'])
    for key, fields in {
        'reported_labelled_credit_sales': ('jof credit sales', 'shell credit sales'),
        'reported_operating_expenses': ('expense',),
        'reported_pos_channels': ('wema', 'monie point'),
    }.items():
        amounts = [number(rows.get(field)) for field in fields]
        known = [amount for amount in amounts if amount is not None]
        metric(key, 'manager_reported_channel_subtotal', sum(known) if known else None, fields)
        metrics[key]['components'] = [
            {'field': field, 'cell': rows[field]['coordinate'], 'value': str(amount),
             'derived_terms': [str(term) for term in aggregate_terms(rows[field]) or []]}
            for field, amount in zip(fields, amounts) if amount is not None
        ]
        metrics[key]['component_coverage'] = {'available': len(known), 'expected': len(fields)}

    setting = ProductReconciliationSettings.objects.filter(
        station=station, product_type=product.upper(), effective_from__lte=day,
    ).order_by('-effective_from').first()
    selling = resolve_price(station, product.upper(), ProductPrice.Kind.SELLING, day)
    landing = resolve_price(station, product.upper(), ProductPrice.Kind.LANDING, day)
    rate = Decimal('0.0425')
    for key, prerequisites in {
        'platform_expected_revenue': ['confirmed non-sales consumption coverage', 'applicable settings and selling price'],
        'platform_pump_revenue': ['confirmed chargeable pump volume', 'applicable selling price'],
        'platform_expected_gross_profit': ['revenue and sales fuel cost'],
        'platform_pump_gross_profit': ['revenue and sales fuel cost'],
        'platform_expected_net_profit': ['gross profit and complete expenses'],
        'platform_pump_net_profit': ['gross profit and complete expenses'],
        'platform_sales_fuel_cost': ['sales litres and applicable landing cost'],
        'expected_remaining_cash': ['confirmed gross cash and cash-paid expenses'],
        'expected_bank_deposit': ['confirmed gross cash and cash-paid expenses'],
        'accounted_revenue': ['recognized, complete sales receipts and credit sales'],
        'cash_discrepancy': ['observed cash and confirmed cash expenses'],
        'bank_discrepancy': ['independent documented settlement and cash coverage'],
    }.items():
        metric(key, 'platform', None, prerequisites)
    if decisions:
        reviewed = reviewed_inputs(inputs, decisions)
        opening, received, closing = (reviewed[k] for k in ('opening', 'received', 'closing'))
        movement = opening + received - closing if None not in (opening, received, closing) else None
        consumption = reviewed['non_sales']
        sales = movement - consumption if None not in (movement, consumption) and movement >= consumption else None
        chargeable = reviewed_chargeable_volume(reviewed)
        if prior is not None and opening is not None and prior != opening and decisions.get('opening litres'):
            findings.append({'category': 'Source inconsistency',
                             'reason': 'Reviewed opening differs from preceding effective closing.',
                             'prior_closing': str(prior), 'opening': str(opening)})
        calibrated = sales + calibration_volume(sales, setting.calibration_rate) if sales is not None and setting else None
        expected_money = calculate_expected_revenue(calibrated, selling['amount']) if None not in (calibrated, selling['amount']) else None
        pump_money = calculate_expected_revenue(chargeable, selling['amount']) if None not in (chargeable, selling['amount']) else None
        cost = calculate_fuel_cost(sales, landing['amount']) if None not in (sales, landing['amount']) else None
        non_sales_cost = calculate_fuel_cost(consumption, landing['amount']) if None not in (consumption, landing['amount']) else None
        channel_sales = [reviewed[k] for k in ('gross_cash', 'pos', 'transfers', 'credit')]
        accounted = sum(channel_sales) if None not in channel_sales else None
        cash_expected = reviewed['gross_cash'] - reviewed['cash_expenses'] if None not in (
            reviewed['gross_cash'], reviewed['cash_expenses'],
        ) else None
        metric('platform_stock_movement', 'platform', movement if movement is not None and movement >= 0 else None,
               ['confirmed stock inputs'])
        metric('platform_chargeable_volume', 'platform', chargeable, ['confirmed chargeable or movement volumes'])
        metric('platform_expected_volume', 'platform', calibrated, ['sales litres and dated settings'])
        metric('platform_expected_revenue', 'platform', expected_money, ['expected litres and applicable price'])
        metric('platform_pump_revenue', 'platform', pump_money, ['chargeable litres and applicable price'])
        metric('platform_sales_fuel_cost', 'platform', cost, ['sales litres and applicable landing cost'])
        for kind, revenue in (('expected', expected_money), ('pump', pump_money)):
            gross = revenue - cost if None not in (revenue, cost) else None
            metric(f'platform_{kind}_gross_profit', 'platform', gross, ['revenue and sales fuel cost'])
            expense = reviewed['expenses']
            metric(f'platform_{kind}_net_profit', 'platform',
                   gross - expense - non_sales_cost if None not in (gross, expense, non_sales_cost) else None,
                   ['gross profit, operating expenses and non-sales fuel cost'])
            difference = revenue - accounted if None not in (revenue, accounted) else None
            metric(f'platform_{kind}_revenue_shortage', 'platform', difference, ['revenue and accounted sales'])
            if setting and difference is not None:
                metrics[f'platform_{kind}_revenue_shortage']['within_tolerance'] = abs(difference) <= setting.financial_tolerance
        metric('accounted_revenue', 'platform', accounted, ['confirmed, complete sales channels'])
        metric('expected_remaining_cash', 'platform', cash_expected, ['confirmed gross cash and cash-paid expenses'])
        bank_valid = cash_expected is not None and cash_expected >= 0
        bank_reason = ('Negative expected deposit requires review.' if cash_expected is not None and cash_expected < 0
                       else 'Confirmed gross cash and cash-paid expenses are required.')
        metric('expected_bank_deposit', 'platform', cash_expected if bank_valid else None, [bank_reason])
        metric('cash_discrepancy', 'platform', cash_expected - reviewed['actual_cash']
               if None not in (cash_expected, reviewed['actual_cash']) else None, ['expected and observed cash'])
        metric('bank_discrepancy', 'platform', cash_expected - reviewed['bank']
               if bank_valid and reviewed['bank'] is not None else None,
               ['Documented trade-date allocated deposits are required.' if bank_valid else bank_reason])
    return {
        **({'review_decisions': decisions} if decisions else {}),
        'inputs': {k: {'value': str(v) if v is not None else None,
                       'cell': rows.get(k, {}).get('coordinate'),
                       'status': 'derived_aggregate' if v is not None and rows[k]['formula'] else
                                 'recorded' if v is not None else 'unavailable',
                       'terms': [str(term) for term in aggregate_terms(rows.get(k)) or []]}
                   for k, v in inputs.items()},
        'manager_metrics': {k: {'value': v['value'], 'cell': v['coordinate'], 'formula': v['formula']}
                            for k, v in rows.items() if k in METRICS},
        'metrics': metrics, 'findings': findings, 'ordinary_overlap': conflict,
        'source': {key: rows['date'][key] for key in ('workbook', 'sheet', 'sha256')},
        'companion_observations': list(companion),
        'scenario_assumptions': {
            'blank_delivery_as_zero': blank_delivery,
            'calibration_rate': '0.0425',
            'non_sales_consumption': 'Assumed zero only in expected revenue and cost scenario',
            'pump_chargeability': 'Reported pump volume assumed chargeable only in pump scenario',
            'prices': 'Reported daily workbook prices',
        },
        'configuration': {'settings_id': setting.pk if setting else None, 'conditional_calibration_rate': str(rate),
                          'selling_price': selling, 'landing_cost': landing},
    }


def prepare(station, start, end, sources, reason='', decisions=()):
    workbooks = []
    rows = defaultdict(dict)
    hashes = set()
    companion = defaultdict(list)
    findings = []
    for name, content in sources:
        sha = hashlib.sha256(content).hexdigest()
        if sha in hashes:
            raise ValueError('Duplicate workbook bytes in bundle.')
        hashes.add(sha)
        sheets = read_workbook(name, content)
        workbooks.append((name, content, sha, sheets))
        for sheet in sheets:
            product = sheet['sheet'].strip().lower()
            for cell in sheet['cells']:
                if not cell['date'] or not start <= cell['date'] <= end:
                    continue
                if product not in PRODUCTS:
                    source_field = cell['field']
                    channel = {'wema': 'wema', 'monie point': 'monie point',
                               'monies point': 'monie point'}.get(source_field)
                    if product == 'pos' and channel and number(cell) is not None:
                        companion[(cell['date'], 'pms')].append({
                            'channel': channel, 'value': str(number(cell)), 'workbook': name,
                            'sheet': sheet['sheet'], 'cell': cell['coordinate'],
                        })
                    continue
                field = cell['field']
                key = cell['date'], product
                if field in rows[key]:
                    raise ValueError(f'Duplicate historical product field on {key}.')
                rows[key][field] = {**cell, 'workbook': name, 'sheet': sheet['sheet'], 'sha256': sha}
        findings.extend({'workbook': name, 'sheet': sheet['sheet'], 'cell': cell['coordinate'],
                         'category': 'Source inconsistency', 'reason': 'Invalid business date token.'}
                        for sheet in sheets for cell in sheet['cells']
                        if cell['field'] == 'date' and cell['day_token'] and cell['date'] is None)
    if not rows:
        raise ValueError('No product days found in the selected dates.')
    legacy = DailyEntry.objects.filter(station=station, entry_date__range=(start, end))
    staged = StageRevision.objects.filter(day__station=station, day__trading_date__range=(start, end))
    legacy_records = list(legacy.order_by('pk').values_list('pk', 'entry_date', 'status'))
    stage_records = list(staged.order_by('pk').values_list('pk', 'day__trading_date', 'status'))
    ordinary_dates = {item[1] for item in legacy_records + stage_records}
    previous = {(v.date, v.product): v for v in HistoricalProductVersion.objects.filter(
        station=station, date__range=(start, end), successor__isnull=True,
    )}
    if decisions and not reason.strip():
        raise ValueError('Review decisions require an audited reason.')
    review = reviewed_values(decisions, {(str(day), product) for day, product in rows})
    for key, version in previous.items():
        if key in rows and version.result.get('review_decisions'):
            scoped = review.setdefault((str(key[0]), key[1]), {})
            for field, decision in version.result['review_decisions'].items():
                scoped.setdefault(field, decision)
    results = {}
    for (day, product), day_rows in sorted(rows.items()):
        prior_day = day - timedelta(days=1)
        previous_close = review.get((str(prior_day), product), {}).get('closing litres')
        prior = Decimal(previous_close['value']) if previous_close else number(rows.get((prior_day, product), {}).get('closing'))
        if prior_day < start:
            adjacent = HistoricalProductVersion.objects.filter(
                station=station, date=prior_day, product=product, successor__isnull=True,
            ).first()
            if adjacent:
                value = adjacent.result.get('review_decisions', {}).get('closing litres') or adjacent.result['inputs']['closing']
                prior = Decimal(value['value']) if value['value'] is not None else None
        candidates = []
        for observation in companion.get((day, product), []):
            source = day_rows.get(observation['channel'])
            amount = number(source)
            candidates.append({
                **observation, 'product_cell': source['coordinate'] if source else None,
                'match': 'same_reported_amount' if amount == Decimal(observation['value']) else 'unresolved',
                'included_in_subtotal': False,
            })
        results[(day, product)] = product_result(
            station, day, product, day_rows, prior, day in ordinary_dates,
            review.get((str(day), product)), candidates,
        )
    manifest = {
        'mapping_version': MAPPING_VERSION, 'station': station.pk, 'organisation': station.organization_id,
        'start': str(start), 'end': str(end), 'sources': sorted((w[0], w[2]) for w in workbooks),
        'reason': reason, 'ordinary_fingerprint': digest([legacy_records, stage_records]),
        'ordinary_conflicts': sorted(map(str, ordinary_dates)),
        'historical_predecessors': sorted(v.pk for v in previous.values()),
        'product_days': len(results), 'source_cells': sum(len(s['cells']) for w in workbooks for s in w[3]),
        'result_fingerprint': digest([(str(d), p, data) for (d, p), data in results.items()]),
        'findings': findings,
        **({'review_decisions': list(decisions)} if decisions else {}),
    }
    # Normalize Decimal/date metadata before storing JSON using Django's default encoder.
    return json.loads(json.dumps(manifest)), workbooks, results, previous


@transaction.atomic
def publish(station, operator, start, end, sources, reviewed_digest, reason, decisions=(), audit_args=None):
    organization_id = station.organization_id
    station = lock_station_for_actor(station, operator, owner_only=True)
    if audit_args and HistoricalAttemptEvent.objects.filter(attempt=audit_args[0], outcome='abandoned').exists():
        raise ValueError('Attempt was marked abandoned before publication.')
    if station.organization_id != organization_id:
        raise ValueError('Station organisation changed after selection.')
    prior_batch = HistoricalImport.objects.filter(station=station, digest=reviewed_digest).first()
    if prior_batch:
        identity = sorted((name, hashlib.sha256(content).hexdigest()) for name, content in sources)
        if (list(map(tuple, prior_batch.plan['sources'])) != identity or prior_batch.start != start
                or prior_batch.end != end or prior_batch.plan['reason'] != reason
                or prior_batch.plan.get('review_decisions', []) != list(decisions)):
            raise ValueError('Retry inputs differ from the committed plan.')
        if audit_args:
            audit_event(*audit_args, 'retried', batch=prior_batch)
        return prior_batch, False
    plan, workbooks, results, previous = prepare(station, start, end, sources, reason, decisions)
    if digest(plan) != reviewed_digest:
        raise ValueError('Stale plan or digest mismatch. Run dry-run again.')
    if previous and not reason.strip():
        raise ValueError('Overlapping historical versions require an audited correction reason.')
    batch = HistoricalImport.objects.create(
        station=station, operator=operator, digest=reviewed_digest, start=start, end=end, plan=plan,
    )
    for name, content, sha, sheets in workbooks:
        workbook = HistoricalWorkbook.objects.create(batch=batch, name=name, sha256=sha, content=content)
        HistoricalSourceCell.objects.bulk_create([
            HistoricalSourceCell(
                workbook=workbook, sheet=sheet['sheet'], coordinate=cell['coordinate'],
                business_date=cell['date'], product=cell['product'],
                source={**{k: v for k, v in cell.items() if k != 'date'},
                        'visibility': sheet['visibility'], 'merged': sheet['merged']},
            )
            for sheet in sheets for cell in sheet['cells']
        ])
    HistoricalProductVersion.objects.bulk_create([
        HistoricalProductVersion(batch=batch, station=station, date=key[0], product=key[1],
                                 predecessor=previous.get(key), result=json.loads(json.dumps(value, default=str)))
        for key, value in results.items()
    ])
    if audit_args:
        audit_event(*audit_args, 'published', batch=batch)
    return batch, True

def audit_event(attempt, station_id, operator_id, source_digest, plan_digest, outcome, **fields):
    return HistoricalAttemptEvent.objects.create(
        attempt=attempt, station_id=station_id, operator_id=operator_id,
        source_digest=source_digest, plan_digest=plan_digest if re.fullmatch(r'[0-9a-f]{64}', plan_digest) else '',
        outcome=outcome, **fields,
    )


def apply(station, operator, start, end, sources, reviewed_digest, reason, decisions=()):
    identity = digest(sorted(hashlib.sha256(content).hexdigest() for _, content in sources))
    args = (uuid4(), station.pk, operator.pk, identity, reviewed_digest)
    audit_event(*args, 'started')
    try:
        batch, created = publish(station, operator, start, end, sources, reviewed_digest, reason, decisions, args)
    except (ValueError, Http404) as exc:
        if not HistoricalAttemptEvent.objects.filter(attempt=args[0], outcome='abandoned').exists():
            audit_event(*args, 'rejected', failure_category='authorization' if isinstance(exc, Http404) else 'validation')
        raise
    except Exception:
        audit_event(*args, 'failed', failure_category='publication')
        raise
    return batch, created
