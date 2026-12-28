"""Evaluate station-scoped conditions and enqueue deduplicated notifications."""
from decimal import Decimal
from django.db import transaction
from django.utils import timezone
from ..models import FinancialCalculation, PhysicalCalculation, RecalculationObligation, OperationalAlert, NotificationRecipient, NotificationOutbox, Station
from .access import lock_station_for_actor
from .financial import station_finding
from .physical import above_capacity, with_current_thresholds
from .stages import official_revisions
from .stage_deadlines import submission_deadline
from .price_history import price_changes
from .submission_answers import ANSWER_REQUIRED


def detected_conditions(station, day):
    """Conditions found, and the kinds or (kind, subject) pairs this data can clear."""
    from ..api.banking import reconciliation
    from ..api.financial import pending_reviews
    if station.operational_cutover and day < station.operational_cutover:
        return {}, set()
    found = {}
    evaluated = {'missing_submission', 'calculation_failure', 'correction_review'}
    def add(kind, subject='', **details):
        found[(kind, str(subject))] = details
    official={r.stage:r for r in official_revisions(station, include_unreviewed=True).filter(day__trading_date=day)}
    for stage in ('operational','financial'):
        revision=official.get(stage)
        if timezone.now() > submission_deadline(day) and (not revision or revision.needs_equipment_review or revision.needs_legacy_review):
            add('missing_submission',stage,stage=stage)
    for item in RecalculationObligation.objects.filter(station=station,trading_date=day,status__in=['failed','incomplete','partial','pending','unavailable']):
        add('calculation_failure',item.stage,status=item.status,reason=item.reason)
    op, fin = official.get('operational'), official.get('financial')
    if fin and not fin.needs_equipment_review and not fin.needs_legacy_review:
        evaluated.add('financial_ambiguity')
        if fin.financial_facts.filter(lineage_ambiguous=True, financial_effect='included').exists():
            add('financial_ambiguity','',revision_id=fin.id)
    physical=PhysicalCalculation.objects.filter(station=station,trading_date=day,current=True,revision=op).first() if op and not op.needs_equipment_review and not op.needs_legacy_review else None
    physical_kinds={'raw_physical','adjusted_physical','stock_movement','delivery','low_inventory'}
    def add_incomplete(result):
        for gap in result.payload.get('incomplete',[]):
            if gap['code']=='blank_line': continue  # A prompt in the daily summary, not a condition to alert on.
            add('incomplete',gap['category'] if gap['code']=='category' else gap['code'],result_id=result.id,answer=gap['code'],
                category=gap['category'],message=gap['message'],amount=gap['amount'],fact_ids=gap['fact_ids'])
    if physical:
        payload=with_current_thresholds(physical)
        evaluated.add(('incomplete','deliveries'))
        add_incomplete(physical)
        if physical.status == 'available':
            evaluated.update(physical_kinds - {'low_inventory'})
            if all(t.get('low_stock') is not None for t in payload.get('tank_groups',[])):
                evaluated.add('low_inventory')
        tanks = payload.get('tank_groups', [])
        if station.operational_cutover and tanks and all(tank.get('raw_within_tolerance') is not None for tank in tanks):
            evaluated.add('raw_physical')
        for tank in tanks:
            subject=tank.get('tank')
            if tank.get('tank_movement_at_most') is not None: evaluated.add(('stock_movement',str(subject)))
            if tank.get('raw_shortage_at_least') is not None: evaluated.add(('raw_physical',str(subject)))
            if tank.get('raw_shortage_at_least_exceeds_tolerance'):
                add('raw_physical',subject,result_id=physical.id,tank=subject,product=tank.get('product'),difference='-'+tank['raw_shortage_at_least'],at_least=True,
                    basis=payload.get('raw_difference_basis'),tolerance=tank.get('physical_tolerance'))
            if tank.get('raw_within_tolerance') is False: add('raw_physical',subject,result_id=physical.id,tank=subject,product=tank.get('product'),difference=tank.get('raw_difference'),basis=payload.get('raw_difference_basis'),tolerance=tank.get('physical_tolerance'),**({'reading_impossible':True} if tank.get('pumped_above_stock') else {}))
            if tank.get('adjusted_within_tolerance') is False: add('adjusted_physical',subject,result_id=physical.id,tank=subject,product=tank.get('product'),observed_rate=tank.get('observed_calibration_rate'),expected_rate=tank.get('calibration_rate'),tolerance=tank.get('calibration_tolerance'))
            if any('negative' in str(reason).lower() for reason in tank.get('reasons',[])) or tank.get('movements_exceeding_fuel') or (tank.get('tank_movement_at_most') or '').startswith('-') or above_capacity(tank) or tank.get('pumped_above_stock'):
                add('stock_movement',subject,result_id=physical.id,tank=subject,product=tank.get('product'),exceeding=tank.get('movements_exceeding_fuel',[])+([{'basis':'stock',**tank['pumped_above_stock']}] if tank.get('pumped_above_stock') else []),**({'above_capacity':found_above} if (found_above:=above_capacity(tank)) else {}))
            if tank.get('low_stock') is True: add('low_inventory',subject,result_id=physical.id,tank=subject,product=tank.get('product'),closing=tank.get('closing'),threshold=tank.get('low_stock_threshold'))
        for row in payload.get('products',[]):
            evaluated.add(('stock_movement',row['product']))
            if row.get('pumped_above_stock'):
                add('stock_movement',row['product'],result_id=physical.id,product=row['product'],exceeding=[{'basis':'stock',**row['pumped_above_stock']}])
        for item in payload.get('movements_on_unused_tanks',[]):
            add('stock_movement',item['tank'],result_id=physical.id,tank=item['tank'],product=item['product'],exceeding=[item])
        for nozzle in payload.get('nozzles',[]):
            if any('negative' in str(reason).lower() for reason in nozzle.get('reasons',[])):
                add('stock_movement',f"nozzle:{nozzle.get('nozzle')}",result_id=physical.id,nozzle=nozzle.get('nozzle'))
        for item in payload.get('deliveries',[]):
            if item.get('discrepancy') is True or item.get('attribution_valid') is False or item.get('tank_in_use') is False:
                add('delivery',item.get('id'),result_id=physical.id,delivery=item.get('id'))
    financial=FinancialCalculation.objects.filter(station=station,trading_date=day,current=True,financial_revision=fin,operational_revision=op,physical_calculation=physical).first() if fin and not fin.needs_equipment_review and not fin.needs_legacy_review else None
    if financial:
        if financial.status == 'available': evaluated.update({'expected_financial','pump_financial','cash','financial_ambiguity'})
        evaluated.update(('incomplete',subject) for subject in
                         ('product','payment_method','unresolved','gross_cash_sales','actual_remaining_cash',*ANSWER_REQUIRED['financial']))
        add_incomplete(financial)
        figures=financial.payload.get('station',{})
        for basis in ('expected','pump'):
            kind=f'{basis}_financial'
            compared=[p for p in financial.payload.get('products',[]) if p.get(f'{basis}_shortage') is not None]
            net=figures.get(f'{basis}_net_discrepancy')
            provable=[p for p in financial.payload.get('products',[]) if basis=='pump' and p.get('pump_shortage_at_least') is not None]
            for p in provable:
                evaluated.update({(kind,p['product']),(kind,'station')})
                if p.get('pump_shortage_at_least_exceeds_tolerance'):
                    add(kind,p['product'],result_id=financial.id,product=p['product'],difference=p['pump_shortage_at_least'],at_least=True,
                        tolerance=p.get('financial_tolerance'),station_net=net,station_net_at_least=figures.get('pump_net_shortage_at_least'))
            if compared:
                evaluated.update((kind,p['product']) for p in compared)
                evaluated.add((kind,'station'))
            elif net is not None or (basis=='pump' and figures.get('pump_net_shortage_at_least') is not None):
                # No fuel can be compared, so earlier per-fuel claims no longer stand either.
                evaluated.add(kind)
                value,least=(station_finding(financial.payload) or (0,False)) if basis=='pump' else (Decimal(str(net)),False)
                if value:
                    add(kind,'station',result_id=financial.id,level='station',net=True,difference=str(value),tolerance=None,
                        unattributed_sales=financial.payload.get('unallocated_sales'),**({'at_least':True} if least else {'reading_impossible':True} if basis=='pump' and figures.get('reading_impossible') else {}),
                        note='Station-level net of all fuels. The fuel is not known for some sales, so this is not a result for any one fuel.')
        for product in financial.payload.get('products',[]):
            subject=product.get('product','')
            if product.get('expected_within_tolerance') is False: add('expected_financial',subject,result_id=financial.id,product=subject,difference=product.get('expected_shortage'),tolerance=product.get('financial_tolerance'))
            if product.get('pump_within_tolerance') is False: add('pump_financial',subject,result_id=financial.id,product=subject,difference=product.get('pump_shortage'),tolerance=product.get('financial_tolerance'),**({'reading_impossible':True} if product.get('reading_impossible') else {}))
        cash=financial.payload.get('cash',{}).get('cash_discrepancy')
        cash_bound=financial.payload.get('cash',{}).get('cash_shortage_at_least')
        if cash is not None or cash_bound is not None: evaluated.add('cash')
        if cash is None and cash_bound is not None: add('cash','',result_id=financial.id,difference=cash_bound,at_least=True)
        if cash is not None and Decimal(str(cash)) != 0: add('cash','',result_id=financial.id,difference=cash)
    if fin and not fin.needs_equipment_review and not fin.needs_legacy_review:
        # Read from price history, not the calculation, and never in `evaluated`:
        # only a review closes it.
        compared={row['product']:row for row in financial.payload.get('price_changes_after_submission',[])} if financial else {}
        for change in price_changes(station,day):
            result=compared.get(change['product'],{})
            add('price_change',change['product'],**{key:str(value) if isinstance(value,Decimal) else value for key,value in change.items() if key!='changes'},
                **{key:result[key] for key in ('at_old_price','at_new_price') if key in result},
                **({'reading_impossible':True} if any(row.get('reading_impossible') for row in (financial.payload.get('products',[]) if financial else []) if row['product']==change['product']) else {}))
    for review in pending_reviews(station,day):
        add('correction_review',review['id'],review_id=review['id'])
    if not station.operational_cutover:
        bank, _ = reconciliation(station, day)
        if bank['expected_deposit'] is not None and bank['discrepancy'] is not None:
            evaluated.add('banking')
            if Decimal(bank['discrepancy']) != 0:
                add('banking', '', status=bank['status'], difference=bank['discrepancy'])
    return found, evaluated


@transaction.atomic
def refresh_day(station, day, actor):
    station = lock_station_for_actor(station, actor, allow_supervisor=True)
    return _refresh_day(station, day)


@transaction.atomic
def refresh_day_for_system(station, day):
    """Operator job or post-commit processing of an authorised station mutation."""
    station = Station.objects.select_for_update(no_key=True).get(pk=station.pk)
    return _refresh_day(station, day)


def _refresh_day(station, day):
    found,evaluated=detected_conditions(station,day)
    existing={(a.kind,a.subject):a for a in OperationalAlert.objects.filter(station=station,trading_date=day)}
    recipients = [] if station.operational_cutover else list(NotificationRecipient.objects.filter(station=station,active=True))
    for key,details in found.items():
        alert=existing.get(key)
        if key[0]=='price_change' and alert and alert.details.get('price_id')==details['price_id']:
            if not alert.active: continue  # Already reviewed; only a newer change reopens it.
            details={**alert.details,**details}
        if alert is None:
            alert=OperationalAlert.objects.create(station=station,trading_date=day,kind=key[0],subject=key[1],details=details)
        elif not alert.active:
            alert.active=True; alert.generation+=1; alert.review_status='unreviewed'; alert.details=details
            alert.save(update_fields=['active','generation','review_status','details','updated_at'])
        elif alert.details != details:
            alert.details=details; alert.save(update_fields=['details','updated_at'])
        for recipient in recipients:
            NotificationOutbox.objects.get_or_create(alert=alert,recipient=recipient,generation=alert.generation)
    for key,alert in existing.items():
        if key not in found and (key[0] in evaluated or key in evaluated) and alert.active:
            alert.active=False; alert.save(update_fields=['active','updated_at'])
    return OperationalAlert.objects.filter(station=station,trading_date=day)


def schedule_refresh(station_id, day):
    """Attempt post-commit detection without making fact capture depend on alerts."""
    def run():
        import logging
        try:
            station=Station.objects.get(pk=station_id)
            refresh_day_for_system(station, day)
        except Exception:
            logging.getLogger(__name__).exception('Alert evaluation failed for station %s date %s',station_id,day)
    transaction.on_commit(run)
