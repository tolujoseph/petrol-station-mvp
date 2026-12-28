"""Plain-language summary of what an owner should look at for one trading day.

Everything here is read from saved records and saved calculations. No figure is
recalculated and no missing figure is guessed.
"""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from django.db.models import F
from ..models import (BankDeposit, FinancialCorrectionReview, Nozzle, OperationalAlert, RecalculationObligation, StageFinancialFact, StageMovement,
                      StageRevision, Tank)
from .financial import station_finding
from .physical import above_capacity, is_outdated, raw_basis_applies
from .price_history import carried_price_cuts, manager_price_changes
from .recalculation_obligations import explain
from .stage_deadlines import LAGOS
from .submission_answers import NAMES, REASON_REQUIRED

FUELS = {'PMS': 'petrol (PMS)', 'AGO': 'diesel (AGO)'}
RECORDS = {'operational': 'pump and tank record', 'financial': 'sales and cash record'}
CALCULATIONS = {'physical': 'fuel check', 'financial': 'sales and cash check'}
GROUPED_LINES = ('credit_sales', 'expense')
SEVERITIES = ('high', 'medium', 'low')
# Causes that already have their own line in the summary.
EXPLAINED_ELSEWHERE = ('submission is missing', 'physical calculation is missing', 'Physical product coverage',
                       'Sales without product attribution', 'Expense payment method', 'Required or valid financial facts',
                       'Negative tank movement', 'exceeds historical tank capacity', 'unresolved or inconsistent classifications')


def plain(value):
    text = f'{Decimal(str(value)).copy_abs().quantize(Decimal("0.01"), ROUND_HALF_UP):,.2f}'
    return text.removesuffix('.00')


def naira(value): return f'₦{plain(value)}'
def litres(value): return f'{plain(value)} L'


def load_context(station, start, end):
    """Everything the summary needs for a page of days, in a fixed number of queries."""
    context = {'tanks': dict(Tank.objects.filter(station=station).values_list('id', 'label')),
               'alerts': defaultdict(dict), 'obligations': {}, 'reviews': defaultdict(list),
               'proposals': defaultdict(list), 'deposits': defaultdict(list),
               'manager_prices': manager_price_changes(station, start, end), 'carried_prices': carried_price_cuts(station, start, end),
               'movements': defaultdict(list), 'money': defaultdict(list),
               'nozzles': {row.id: (f'Pump {row.pump.label}, nozzle {row.label}', row.pump.product_type)
                           for row in Nozzle.objects.filter(pump__station=station).select_related('pump')}}
    dates = (start, end)
    for alert in OperationalAlert.objects.filter(station=station, trading_date__range=dates):
        context['alerts'][alert.trading_date][(alert.kind, alert.subject)] = alert
    for row in RecalculationObligation.objects.filter(station=station, trading_date__range=dates):
        context['obligations'][(row.trading_date, row.stage)] = row
    for row in FinancialCorrectionReview.objects.filter(revision__day__station=station, revision__day__trading_date__range=dates,
                                                        reviewed_at__isnull=True).select_related('revision__day').order_by('id'):
        context['reviews'][row.revision.day.trading_date].append(row)
    for row in StageRevision.objects.filter(day__station=station, day__trading_date__range=dates,
                                            status='proposed').select_related('day').order_by('id'):
        context['proposals'][row.day.trading_date].append(row)
    for row in BankDeposit.objects.filter(station=station, deposit_date__range=dates, published_at__isnull=True,
                                          proposed_replacement_for__current=True).order_by('id'):
        context['deposits'][row.deposit_date].append(row)
    official = {'revision__day__station': station, 'revision__day__trading_date__range': dates, 'revision__status': 'submitted'}
    for row in StageMovement.objects.filter(quantity__gt=0, **official).select_related('tank').order_by('id'):
        context['movements'][row.revision_id].append(row)
    for row in StageFinancialFact.objects.filter(classification__in=('credit_sales', 'repayment', 'expense'), financial_effect='included', amount__gt=0,
                                                 **official).select_related('field_version').order_by('id'):
        context['money'][row.revision_id].append(row)
    return context


def day_attention(day, stages, revisions, physical, financial, context, product=None):
    """Ordered findings for one day.

    `stages` is the stage status shown to the owner, `revisions` the official
    revision per stage, and `physical`/`financial` the current results only.
    With `product`, other fuels and station-level money are left out.
    """
    items, alerts = [], context['alerts'].get(day, {})

    def add(code, severity, message, alert=None, **values):
        found = alerts.get(alert) if alert else None
        item = {'code': code, 'severity': severity, 'message': message,
                **{key: value for key, value in values.items() if value is not None}}
        if found and found.active:
            item['alert_id'] = found.id
        items.append(item)

    for stage, name in RECORDS.items():
        state = stages[stage]
        if state['state'] == 'submitted':
            continue
        alert = ('missing_submission', stage)
        if state['state'] == 'incomplete':
            add('record_needs_review', 'high', f'The {name} was submitted but needs your review before it can be used.', alert, stage=stage)
            continue
        started = ' It has been started but not submitted.' if state['state'] == 'draft' else ''
        if state['overdue']:
            add('overdue_record', 'high', f'The {name} is overdue.{started}', alert, stage=stage)
        else:
            add('missing_record', 'medium', f'The {name} has not been submitted yet.{started}', alert, stage=stage)

    for calculation, result, needed in (('physical', physical, bool(revisions.get('operational'))),
                                        ('financial', financial, any(revisions.values()))):
        name, alert = CALCULATIONS[calculation], ('calculation_failure', calculation)
        obligation = context['obligations'].get((day, calculation))
        if result is None:
            source = 'operational' if calculation == 'physical' else None
            blocked = [stage for stage in stages if stages[stage]['state'] == 'incomplete' and source in (None, stage)]
            if not needed or blocked:
                continue
            if obligation and obligation.status == 'failed':
                add('calculation_failed', 'high', f'The {name} could not be calculated. The submitted record is safe; run the calculation again.', alert)
            else:
                add('calculation_pending', 'medium', f'The {name} has not been calculated yet.', alert)
            continue
        if obligation and obligation.status == 'failed':
            add('calculation_failed', 'high', f'The latest attempt to recalculate the {name} failed. The figures shown are from the earlier calculation.', alert)
        reasons = [reason for reason in explain(result.payload) if not any(text in reason for text in EXPLAINED_ELSEWHERE)
                   and not (calculation == 'financial' and 'Official physical calculation' in reason)]
        if product:
            tanks = [f"Tank {tank.get('tank')}:" for tank in result.payload.get('tank_groups', []) if tank.get('product') != product]
            other = tanks + [f'{fuel}:' for fuel in FUELS if fuel != product]
            other += [f'Nozzle {key}:' for key, (_, fuel) in context['nozzles'].items() if fuel != product]
            reasons = [reason for reason in reasons if not reason.startswith(tuple(other))]
        if result.status != 'available' and reasons:
            for tank_id, label in context['tanks'].items():
                reasons = [reason.replace(f'Tank {tank_id}: ', f'{label}: ') for reason in reasons]
            for nozzle_id, (label, _) in context['nozzles'].items():
                reasons = [reason.replace(f'Nozzle {nozzle_id}: ', f'{label}: ') for reason in reasons]
            add('calculation_partial', 'medium', f'The {name} is incomplete. ' + ' '.join(reasons), alert)

    for result in (physical, financial):
        for gap in (result.payload.get('incomplete', []) if result else []):
            if gap['code'] == 'blank_line': continue
            amount = gap.get('amount')
            hidden = hidden_shortage(result.payload, gap['code']) if not product else ''
            subject = gap.get('category') if gap['code'] == 'category' else gap['code']
            add('incomplete_answer', 'high' if hidden else 'medium', gap['message'] + (f' Amount: {naira(amount)}.' if amount is not None else '') + hidden,
                ('incomplete', subject), amount=amount, answer=gap['code'], category=gap.get('category'))

    if physical:
        lower_meters(add, physical.payload, context['nozzles'], product)
        fuel_findings(add, physical.payload, context['tanks'], product)
    if any(row and is_outdated(row.payload) for row in (physical, financial)) and not any(item['code'] == 'calculation_outdated' for item in items):
        add('calculation_outdated', 'medium', 'The saved results for this day were worked out before the current checks were added. They need recalculating.')
    if financial:
        money_findings(add, financial.payload, product)

    price_findings(add, alerts, financial, product)

    official = {row.id for row in revisions.values() if row}
    for row in context['proposals'].get(day, []):
        if row.previous_revision_id in official:
            add('correction_waiting', 'medium', f'A correction to the {RECORDS[row.stage]} is waiting for your review.', revision=row.id)
    for row in context['reviews'].get(day, []):
        change = row.sales_change
        effect = f' It changed recorded sales by {"+" if change > 0 else "-"}{naira(change)}.' if change else ''
        add('correction_waiting', 'medium', f'A published change to the sales and cash record is waiting for your review.{effect}',
            ('correction_review', str(row.id)), revision=row.revision_id)
    for row in context['deposits'].get(day, []):
        if not product:
            add('correction_waiting', 'medium', 'A correction to a reported bank deposit is waiting for your review.', amount=str(row.amount))

    unsettled = any(stages[stage]['state'] != 'submitted' for stage in RECORDS) or not physical or not financial
    if not items and (unsettled or physical.status != 'available' or financial.status != 'available'):
        add('records_incomplete', 'medium', 'The records or results for this day are not complete.')
    # Added last: a blank line or a permitted price change does not explain an incomplete day.
    if financial and not product:
        blank_line_findings(add, financial.payload)
    for change in context['manager_prices'].get(day, []):
        if not product or change['product'] == product:
            manager_price(add, change, physical)
    prices = {row['product']: [(row.get(key) or {}).get('amount') for key in ('selling_price', 'landing_cost')] for row in financial.payload.get('products', [])} if financial else {}
    for row in context['movements'].get(revisions['operational'].id if revisions.get('operational') else None, []):
        if not product or row.tank.product_type == product:
            fuel_movement(add, row, *prices.get(row.tank.product_type, (None, None)))
    if physical:
        capacity_missing(add, physical.payload, context['tanks'], product)
    for change in context['carried_prices'].get(day, []):
        if any(revisions.values()) and (not product or change['product'] == product):
            carried_price(add, change)
    if revisions.get('financial') and not product:
        recorded_money(add, context['money'].get(revisions['financial'].id, []))
    return sorted(items, key=lambda item: SEVERITIES.index(item['severity']))


def hidden_shortage(payload, code):
    """Said when an uncertain amount is all that stands between the owner and a shortage."""
    cash, station = payload.get('cash', {}), payload.get('station', {})
    text = ''
    if code in ('unresolved', 'payment_method') and cash.get('cash_shortage_before_uncertain') is not None:
        text += f" Without the uncertain amounts, counted cash would be {naira(cash['cash_shortage_before_uncertain'])} less than expected."
    if code == 'unresolved' and station.get('pump_net_shortage_before_uncertain') is not None:
        text += f" Without them, recorded sales would be {naira(station['pump_net_shortage_before_uncertain'])} less than the pumps show, net of all fuels."
    return text


def recorded_money(add, rows):
    """Credit, repayments and expenses as recorded, so the owner can compare them. Nothing here is a finding."""
    def by_name(kind, unnamed):
        found = {}
        for row in rows:
            if row.classification != kind: continue
            name = row.field_version.name if row.field_version_id else ' '.join(row.recipient.split())
            # The same customer typed with different capitals is one customer.
            entry = found.setdefault(name.casefold(), {'name': name or unnamed, 'amount': Decimal('0')})
            entry['amount'] += row.amount
        return [{'name': entry['name'], 'amount': str(entry['amount'])} for entry in found.values()], sum((entry['amount'] for entry in found.values()), Decimal('0'))
    def listed(items, key): return ', '.join(f'{item[key]} {naira(item["amount"])}' for item in items)
    customers, total = by_name('credit_sales', 'No customer named')
    if customers:
        add('new_credit', 'low', f'New credit given: {naira(total)}. {listed(customers, "name")}.', amount=str(total), customers=customers)
    customers, total = by_name('repayment', 'No customer named')
    if customers:
        add('repayment', 'low', f'Old credit paid back: {naira(total)}. {listed(customers, "name")}. This is not included in the cash expected. '
            'It may have been paid in cash or by transfer, so compare it with the cash count.', amount=str(total), customers=customers)
    spent = [row for row in rows if row.classification == 'expense']
    if spent:
        items = [{'description': ', '.join(dict.fromkeys(text for text in (row.field_version.name if row.field_version_id else '', ' '.join(row.description.split()),
                                                                           ' '.join(row.recipient.split())) if text)) or 'No description',
                  'amount': str(row.amount), 'payment_method': row.payment_method.strip().lower() or 'unknown'} for row in spent]
        total = sum((row.amount for row in spent), Decimal('0'))
        cash = sum((Decimal(item['amount']) for item in items if item['payment_method'] == 'cash'), Decimal('0'))
        add('expenses', 'low', f'Expenses recorded: {naira(total)}, of which {naira(cash)} was paid in cash. {listed(items, "description")}.',
            amount=str(total), cash_amount=str(cash), expenses=items)


def carried_price(add, change):
    since = change['since']
    add('price_set_by_manager', 'low', f"The {FUELS.get(change['product'], change['product'])} selling price is still {naira(change['new_price'])}, set by "
        f"{change['changed_by_name']} from {since.day} {since:%B %Y} in place of {naira(change['old_price'])}. An owner has not set or reviewed a price since.",
        product=change['product'], old_price=str(change['old_price']), new_price=str(change['new_price']), changed_by=change['changed_by'],
        changed_at=change['changed_at'].astimezone(LAGOS).isoformat(), since=since.isoformat())


MOVEMENT_USES = {'return': 'returned to the tank', 'other': 'used for another purpose', 'generator': 'used by the generator',
                 'vehicle': 'used by a vehicle', 'calibration': 'used for calibration'}


def fuel_movement(add, row, price, cost):
    """Fuel recorded as not sold. Neutral wording: this is a record to check, not a finding."""
    how = 'through a pump nozzle' if row.through_nozzle else 'straight from the tank'
    message = f'{row.tank.label}: {litres(row.quantity)} {MOVEMENT_USES.get(row.kind, row.kind)}, {how}, was recorded by the manager.'
    # Only metered fuel comes off the pump litres that are compared with sales.
    value = row.quantity * Decimal(price) if row.through_nozzle and price is not None else None
    if value is not None:
        message += f' It is not counted as sold; at the selling price it is worth {naira(value)}.'
    # Fuel straight from the tank was never on the pumps, so it is shown at what it cost.
    cost_value = row.quantity * Decimal(cost) if not row.through_nozzle and cost is not None else None
    if cost_value is not None:
        message += f' At landing cost it is worth {naira(cost_value)}.'
    note = ' '.join(row.description.split())
    message += f' Reason given: {note.rstrip(".")}.' if note else ' No reason was given.' if row.kind in REASON_REQUIRED or not row.through_nozzle else ''
    add('fuel_movement', 'medium' if row.kind in REASON_REQUIRED else 'low', message + ' Please check.', kind=row.kind, litres=str(row.quantity),
        tank=row.tank_id, product=row.tank.product_type, through_nozzle=row.through_nozzle, description=note or None,
        amount=str(value) if value is not None else None, cost_amount=str(cost_value) if cost_value is not None else None, movement=row.id)


def blank_line_findings(add, payload):
    """One entry per blank cash, POS or transfer line; credit and expense lines, usually blank, share one each."""
    gaps = payload.get('incomplete', [])
    # A category with no answer at all already has its own entry.
    unanswered = {gap['category'] for gap in gaps if gap['code'] == 'category'}
    grouped = defaultdict(list)
    for gap in gaps:
        if gap['code'] != 'blank_line' or gap['category'] in unanswered: continue
        if gap['category'] in GROUPED_LINES:
            grouped[(gap['category'], bool(gap.get('added_later')))].append(gap['field_name'])
        else:
            add('blank_line', 'medium', gap['message'], category=gap['category'], lines=[gap['field_name']])
    for (category, added_later), names in grouped.items():
        message = (f"Not filled in under {NAMES[category]}: {', '.join(names)}. Added after the record was started." if added_later
                   else f"Left blank under {NAMES[category]}: {', '.join(names)}.")
        add('blank_line', 'low', message, category=category, lines=names)


# An exact figure is kept when a reading behind it is impossible, or typing one would hide a shortage.
UNRELIABLE = ' A {} for this day is not possible, so this amount cannot be relied on until it is corrected.'
CAPACITY_READINGS = {'opening': 'the opening fuel of {} is', 'closing': 'the closing reading of {} is', 'delivery': 'one delivery of {} is'}


def lower_meters(add, payload, nozzles, product):
    """A meter that ended below its opening hides that pump's sales, so it is never a quiet note."""
    for item in payload.get('nozzles', []):
        name, fuel = nozzles.get(item['nozzle'], (f"Nozzle {item['nozzle']}", None))
        if item.get('movement') is None or Decimal(item['movement']) >= 0 or (product and fuel != product): continue
        said = 'The manager checked it and says it is right. ' if item.get('lower_confirmed') else ''
        add('meter_lower', 'high', f"{name}: the meter ended at {litres(item['closing'])}, below its opening of {litres(item['opening'])}. {said}"
            'The fuel sold through it cannot be worked out until this is settled. If the meter was replaced or reset, record it under Replaced pump meter. '
            'If not, check the photo and correct the reading.', ('calculation_failure', 'physical'), product=fuel, nozzle=item['nozzle'])


def fuel_findings(add, payload, tanks, product):
    unused = [(item['tank'], item['product'], item['claimed'], 'movement') for item in payload.get('movements_on_unused_tanks', [])]
    unused += [(item['tank'], item['product'], item['received'], 'delivery') for item in payload.get('deliveries', [])
               if item.get('tank_in_use') is False and Decimal(item['received'])]
    for tank in payload.get('tank_groups', []):
        if product and tank.get('product') != product: continue
        name = tanks.get(tank['tank'], f"Tank {tank['tank']}")
        elsewhere = [(tanks.get(key, 'another tank'), amount, kind, key) for key, fuel, amount, kind in unused if fuel == tank.get('product')]
        booked = ''.join(f' {litres(amount)} was also {"entered as delivered to" if kind == "delivery" else "booked on"} {label}, which was not in use that day.'
                         for label, amount, kind, _ in elsewhere)
        others = {'booked_elsewhere': [{'tank': key, 'litres': str(amount), 'kind': kind} for _, amount, kind, key in elsewhere]} if elsewhere else {}
        impossible = above_capacity(tank)
        for item in impossible:
            if item.get('bought'):
                add('reading_above_capacity', 'high', f"{name}: one delivery of {litres(item['litres'])} was entered as bought, more than the tank holds ({litres(item['capacity'])}). "
                    'The figure or the recorded capacity is wrong. Please check.', ('stock_movement', str(tank['tank'])), litres=str(item['litres']),
                    capacity=str(item['capacity']), reading='delivery', delivery=item['delivery'], product=tank.get('product'), tank=tank['tank'])
                continue
            add('reading_above_capacity', 'high', f"{name}: {CAPACITY_READINGS[item['reading']].format(litres(item['litres']))} more than the tank holds "
                f"({litres(item['capacity'])}). The figure or the recorded capacity is wrong, so a fuel shortage cannot be ruled out. Please check.",
                ('stock_movement', str(tank['tank'])), litres=str(item['litres']), capacity=str(item['capacity']), reading=item['reading'],
                delivery=item.get('delivery'), product=tank.get('product'), tank=tank['tank'])
        metered = tank.get('pumped_above_stock')
        if metered:
            add('movement_exceeds_fuel', 'high', f"{name}: its pumps recorded {litres(metered['claimed'])}, but this tank can have held only {litres(metered['moved'])} that day, "
                'counting every recorded delivery. A meter or tank reading may be wrong, or a delivery may be missing. Please check.',
                ('stock_movement', str(tank['tank'])), litres=str(metered['claimed']), moved_litres=str(metered['moved']), product=tank.get('product'), tank=tank['tank'])
        flag = {'reading_impossible': True} if metered else {}
        for item in tank.get('movements_exceeding_fuel', []):
            add('movement_exceeds_fuel', 'high', f"{name}: {litres(item['claimed'])} was entered as fuel "
                + (f"returned or used through the nozzles, but they pumped only {litres(item['moved'])}." if item['basis'] == 'meter'
                   else f"used but not sold, but only {litres(item['moved'])} left the tank.") + ' The entry is larger than the fuel that moved. Please check it.',
                ('stock_movement', str(tank['tank'])), litres=str(item['claimed']), moved_litres=str(item['moved']), product=tank.get('product'), tank=tank['tank'])
        if tank.get('raw_shortage_at_least_exceeds_tolerance'):
            add('fuel_shortage', 'high', f"{name}: at least {litres(tank['raw_shortage_at_least'])} left the tank and is not explained by pump sales. "
                f'Every recorded use is allowed for; the tank and meter readings are assumed to be right.{booked}', ('raw_physical', str(tank['tank'])),
                litres=str(Decimal(tank['raw_shortage_at_least'])), product=tank.get('product'), tank=tank['tank'], at_least=True, **others)
        moved = tank.get('tank_movement') if tank.get('tank_movement') is not None else tank.get('tank_movement_at_most')
        doubted = any(not item.get('bought') for item in impossible)
        if moved is not None and (rise := Decimal(moved)) < 0:
            add('tank_rise', 'high', f"{tanks.get(tank['tank'], 'Tank')}: the tank ended the day with {litres(rise)} more than its opening fuel and recorded "
                'deliveries allow. A delivery may be missing or a reading may be wrong. Please check.' + (UNRELIABLE.format('tank reading or delivery') if doubted else ''),
                ('stock_movement', str(tank['tank'])), litres=str(abs(rise)), product=tank.get('product'), tank=tank['tank'], **({'reading_impossible': True} if doubted else {}))
        difference = tank.get('raw_difference')
        if not raw_basis_applies(payload, tank):
            label = tanks.get(tank['tank'], f"Tank {tank['tank']}")
            stored = 'no figure' if difference is None else f"{litres(difference)} {'short' if Decimal(difference) < 0 else 'over'}"
            add('calculation_outdated', 'high' if tank.get('raw_within_tolerance') is False else 'medium',
                f'{label}: the saved fuel difference ({stored}) was worked out before recorded own use and returns were taken out. It needs recalculating.',
                ('raw_physical', str(tank['tank'])), product=tank.get('product'), tank=tank['tank'])
            continue
        if tank.get('raw_within_tolerance') is not False or difference is None: continue
        value, label = Decimal(difference), tanks.get(tank['tank'], f"Tank {tank['tank']}")
        short = value < 0
        message = (f'{label}: {litres(value)} left the tank and is not explained by pump sales or recorded own use.' if short
                   else f'{label}: the pumps recorded {litres(value)} more for sale than left the tank for sale.')
        add('fuel_shortage' if short else 'fuel_excess', 'high' if short else 'medium', message + booked + (UNRELIABLE.format('meter reading') if metered else ''), ('raw_physical', str(tank['tank'])),
            litres=str(abs(value)), product=tank.get('product'), tank=tank['tank'], **others, **flag)
    for row in payload.get('products', []):
        if (item := row.get('pumped_above_stock')) and (not product or row['product'] == product):
            add('movement_exceeds_fuel', 'high', f"Pumps with no tank recorded for them pumped {litres(item['claimed'])} of {FUELS.get(row['product'], row['product'])}, but the station can have held only "
                f"{litres(item['moved'])} that day, counting every recorded delivery. A meter or tank reading may be wrong, or a delivery may be missing. Please check.",
                ('stock_movement', row['product']), litres=str(item['claimed']), moved_litres=str(item['moved']), product=row['product'])
    for item in payload.get('movements_on_unused_tanks', []):
        if product and item['product'] != product: continue
        add('movement_exceeds_fuel', 'high', f"{tanks.get(item['tank'], 'Tank')}: {litres(item['claimed'])} was entered as fuel not sold, but this tank was not in use that day. "
            'Please check it.', ('stock_movement', str(item['tank'])), litres=str(item['claimed']), moved_litres='0', product=item['product'], tank=item['tank'])
    products = {tank.get('tank'): tank.get('product') for tank in payload.get('tank_groups', [])}
    unlikely = {item['delivery'] for tank in payload.get('tank_groups', []) for item in above_capacity(tank) if item.get('delivery')}
    for item in payload.get('deliveries', []):
        fuel = products.get(item.get('tank')) or item.get('product')
        if product and fuel != product: continue
        label, alert = tanks.get(item.get('tank'), f"Tank {item.get('tank')}"), ('delivery', str(item.get('id')))
        if item.get('discrepancy') is True:
            missing = Decimal(item['shortage'])
            short = missing > 0
            add('delivery_shortage' if short else 'delivery_excess', 'high' if short else 'medium',
                f"{label}: {litres(item['purchased'])} was bought but {litres(item['received'])} was received, {litres(missing)} {'short' if short else 'over'}."
                + (UNRELIABLE.format('delivery') if item.get('id') in unlikely else ''),
                alert, litres=str(abs(missing)), product=fuel, tank=item.get('tank'), **({'reading_impossible': True} if item.get('id') in unlikely else {}))
        if item.get('tank_in_use') is False and Decimal(item['received']):
            add('delivery_tank_not_in_use', 'medium', f"{label}: {litres(item['received'])} was entered as delivered, but this tank was not listed as in use that day. "
                'Put the tank in use for this date, or have the delivery corrected.', alert, litres=str(item['received']), product=fuel, tank=item['tank'], delivery=item['id'])
        if item.get('attribution_valid') is False:
            add('delivery_date', 'medium', f"{label}: a delivery is dated {item.get('delivery_date')}, not this trading day.",
                alert, product=fuel, tank=item.get('tank'))


def capacity_missing(add, payload, tanks, product):
    for tank in payload.get('tank_groups', []):
        if tank.get('capacity_known') is False and (not product or tank.get('product') == product):
            add('tank_capacity_missing', 'low', f"{tanks.get(tank['tank'], 'Tank')}: no capacity is recorded for this tank, so an impossible tank reading or delivery cannot be caught. "
                'Please record it.', product=tank.get('product'), tank=tank['tank'])


def money_findings(add, payload, product):
    least, net, doubted = [], payload.get('station', {}).get('pump_net_discrepancy'), payload.get('station', {}).get('reading_impossible')
    for row in payload.get('products', []):
        if row.get('pump_shortage_at_least_exceeds_tolerance'): least.append(row)
    for row in payload.get('products', []):
        difference = row.get('pump_shortage')
        if (product and row.get('product') != product) or row.get('pump_within_tolerance') is not False: continue
        value, fuel = Decimal(difference), FUELS.get(row['product'], row['product'])
        short = value > 0
        add('sales_shortfall' if short else 'sales_excess', 'high' if short else 'medium',
            f"Recorded sales of {fuel} are {naira(value)} {'less' if short else 'more'} than the pumps show."
            + (UNRELIABLE.format('meter reading') if row.get('reading_impossible') else ''),
            ('pump_financial', row['product']), amount=str(abs(value)), product=row['product'], **({'reading_impossible': True} if row.get('reading_impossible') else {}))
    # The station's net covers the same naira, so it is told with these and not again.
    bounded = sum((Decimal(row['pump_shortage_at_least']) for row in least), Decimal('0'))
    whole = (f" Whole station, net of all fuels: {naira(net)} {'less' if Decimal(net) > 0 else 'more'} than the pumps show{', counting a meter reading that is not possible' if doubted else ''}."
             if not product and net is not None and Decimal(net) and Decimal(net) != bounded else '')
    net_least = payload.get('station', {}).get('pump_net_shortage_at_least')
    if not product and net is None and net_least is not None and Decimal(net_least) > bounded:
        whole = f' Whole station, net of all fuels: at least {naira(net_least)} less than the pumps show.'
    for index, row in enumerate(row for row in least if not product or row['product'] == product):
        value, fuel = row['pump_shortage_at_least'], FUELS.get(row['product'], row['product'])
        add('sales_shortfall', 'high', f'Recorded sales of {fuel} are at least {naira(value)} less than the pumps show, '
            f"with every uncertain entry counted in the manager's favour. The meter readings are assumed to be right.{whole if not index else ''}",
            ('pump_financial', row['product']), amount=str(Decimal(value)), product=row['product'], at_least=True)
    if product: return
    if found := station_finding(payload):
        value, at_least = found
        short = value > 0
        if at_least:
            message, extra = f'recorded sales are at least {naira(value)} less than the pumps show, even if every uncertain amount was a sale. The meter readings are assumed to be right. ', {'at_least': True}
        else:
            message, extra = f"recorded sales are {naira(value)} {'less' if short else 'more'} than the pumps show. ", {'reading_impossible': True} if doubted else {}
        add('sales_shortfall' if short else 'sales_excess', 'high' if short else 'medium',
            f'Whole station, net of all fuels: {message}This cannot be split by fuel because the fuel is not known for some sales.' + (UNRELIABLE.format('meter reading') if extra.get('reading_impossible') else ''),
            ('pump_financial', 'station'), amount=str(abs(value)), level='station', net=True, **extra)
    cash = payload.get('cash', {})
    expected, difference = cash.get('expected_remaining_cash'), cash.get('cash_discrepancy')
    if expected is not None and Decimal(expected) < 0:
        add('negative_expected_cash', 'high', f'Cash expenses are {naira(expected)} more than the cash sales recorded. Check where that cash came from.',
            ('cash', ''), amount=str(abs(Decimal(expected))))
    others = cash.get('other_cash_movements') or {}
    moved = [name if amount is None else f'{name} {naira(amount)}'
             for key, name in (('repayment', 'credit repayments'), ('deposit', 'deposits'), ('owner_drawing', 'owner drawings'), ('imprest', 'imprest'))
             if key in others and ((amount := others[key]) is None or Decimal(amount))]
    note = f" Not counted in this figure: {', '.join(moved)}." if moved else ''
    if difference is None and cash.get('cash_shortage_at_least') is not None:
        value = cash['cash_shortage_at_least']
        add('cash_shortfall', 'high', f'Counted cash is at least {naira(value)} less than expected, even if every uncertain amount was paid out in cash. The recorded cash sales and count are assumed to be right.{note}',
            ('cash', ''), amount=str(Decimal(value)), at_least=True)
    if difference is not None and Decimal(difference):
        value = Decimal(difference)
        short = value > 0
        add('cash_shortfall' if short else 'cash_excess', 'high' if short else 'medium',
            f"Counted cash is {naira(value)} {'less' if short else 'more'} than expected ({naira(cash['actual_remaining_cash'])} counted, "
            f"{'-' if Decimal(expected) < 0 else ''}{naira(expected)} expected).{note}", ('cash', ''), amount=str(abs(value)))


def manager_price(add, change, physical):
    name, old = FUELS.get(change['product'], change['product']), change['old_price']
    when = change['changed_at'].astimezone(LAGOS)
    changed = f"changed from {naira(old)} to {naira(change['new_price'])}" if old is not None else f"set to {naira(change['new_price'])}"
    before = ' before the sales record was submitted' if change['submitted'] else ''
    # A first price has nothing to compare with; replacing one changes what the pumps are worth.
    row = next((row for row in physical.payload.get('products', []) if row['product'] == change['product']), {}) if physical else {}
    pumped = row.get('chargeable_pump_volume')
    effect, worth = '', {}
    if old is not None and pumped is not None:
        before_change, after_change = Decimal(pumped) * old, Decimal(pumped) * change['new_price']
        worth = {'litres': pumped, 'pump_revenue_at_old_price': str(before_change), 'pump_revenue_at_new_price': str(after_change)}
        effect = (f' For the {litres(pumped)} pumped for sale, pump revenue is {naira(before_change)} at the old price and {naira(after_change)} at the new price, '
                  f"{naira(after_change - before_change)} {'less' if after_change < before_change else 'more'}.")
        if row.get('reading_impossible'):
            effect += UNRELIABLE.format('meter reading'); worth['reading_impossible'] = True
    add('price_set_by_manager', 'medium' if old is not None else 'low', f"The {name} selling price for this day was {changed} by {change['changed_by_name']} on "
        f"{when.day} {when:%B %Y at %H:%M}{before}.{effect}", product=change['product'], old_price=str(old) if old is not None else None,
        new_price=str(change['new_price']), changed_by=change['changed_by'], changed_at=when.isoformat(), **worth)


def price_findings(add, alerts, financial, product):
    """Unreviewed changes, from the alert or, before one exists, from the saved result."""
    changes = {row['product']: row for row in (financial.payload.get('price_changes_after_submission', []) if financial else [])}
    for (kind, subject), alert in alerts.items():
        if kind != 'price_change': continue
        if alert.active:
            changes[subject] = {**changes.get(subject, {}), **alert.details}
        elif changes.get(subject, {}).get('price_id') == alert.details.get('price_id'):
            changes.pop(subject, None)
    for fuel, change in sorted(changes.items()):
        if product and fuel != product: continue
        old, new = change.get('old_price'), change.get('new_price')
        name = FUELS.get(fuel, fuel)
        if old is None:
            message = f"The {name} selling price was first entered ({naira(new) if new is not None else 'no price'}) after the sales record was submitted"
        elif old == new:
            message = f'The {name} selling price was changed and then put back to {naira(new)} after the sales record was submitted'
        else:
            message = f"The {name} selling price was changed from {naira(old)} to {naira(new) if new is not None else 'no price'} after the sales record was submitted"
        message += f" by {change.get('changed_by_name') or 'an unknown user'}."
        message += f" Reason given: {change['reason'].strip().rstrip('.')}." if (change.get('reason') or '').strip() else ' No reason was given.'
        before, after, flag = change.get('at_old_price') or {}, change.get('at_new_price') or {}, {}
        result = financial.payload if financial else {}
        doubted = {'': any(row.get('reading_impossible') for row in result.get('products', []) if row['product'] == fuel)}
        for key, scope in (('pump_shortage', ''), ('station_pump_net_discrepancy', ' for the whole station, net')):
            if before.get(key) is None or after.get(key) is None or (product and scope): continue
            def says(value):
                value = Decimal(value)
                return f"{naira(value)} {'short' if value > 0 else 'over'}" if value else 'no difference'
            message += f' Recorded sales against the pumps{scope}: {says(before[key])} at the old price, {says(after[key])} at the new price.'
            if doubted.get(scope, result.get('station', {}).get('reading_impossible')):
                message += UNRELIABLE.format('meter reading'); flag = {'reading_impossible': True}
            break
        add('price_change', 'high', message, ('price_change', fuel), product=fuel, **flag)
