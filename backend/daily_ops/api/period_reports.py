"""Conservative owner period totals from authoritative current daily results."""
from decimal import Decimal, InvalidOperation
from django.http import Http404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from django.db.models import Sum
from ..models import BankAllocation, FinancialCalculation, PhysicalCalculation
from ..services.physical import raw_basis_applies
from ..services.stages import official_revisions
from .business_dates import inclusive_dates
from .foundation import query_date, station_for
from .historical_projection import historical_days, legacy_days, project_day, project_period


FINANCIAL = ('expected_revenue','pump_revenue','accounted_revenue','sales_fuel_cost','operating_expenses',
             'expected_gross_profit','pump_gross_profit','expected_net_profit','pump_net_profit',
             'expected_shortages','expected_excesses','pump_shortages','pump_excesses',
             'expected_net_discrepancy','pump_net_discrepancy')
PHYSICAL = ('delivered','tank_movement','pump_movement','sales_related_tank_volume','chargeable_pump_volume',
            'expected_sales_volume','raw_shortages','raw_excesses','adjusted_shortages','adjusted_excesses')
CASH = ('gross_cash_sales','actual_remaining_cash','expected_bank_deposit')
BANK = ('allocated_deposits','outstanding','excess','discrepancy')
SALES = ('gross_cash_sales','pos_sales','sales_transfer','credit_sales')


# Totals worked out from nozzle meters, so an impossible meter reading reaches them.
METER_BASED = {'financial.'+key for key in FINANCIAL if key.startswith('pump_')} | {
    'physical.pump_movement','physical.chargeable_pump_volume','physical.raw_shortages','physical.raw_excesses','physical.adjusted_shortages','physical.adjusted_excesses'}


def impossible_note(dates):
    if len(dates) > 5: return f'Not reliable: rests on impossible meter readings on {len(dates)} dates, listed in the note for this period.'
    return f"Not reliable: rests on an impossible meter reading on {', '.join(dates)}."


def period_notes(bucket):
    """Plain sentences that must travel with a period's totals."""
    notes=[]
    if dates:=bucket['reading_impossible_dates']:
        notes.append(f"Impossible meter reading on {', '.join(dates)}. Totals that use pump figures for these dates are marked not reliable.")
    if dates:=bucket['missing_stage_dates']:
        more=f' and {len(dates)-31} more' if len(dates)>31 else ''
        notes.append(f"Records are missing or need review for {len(dates)} of {bucket['days']} days: {', '.join(dates[:31])}{more}. Totals marked incomplete leave days out.")
    return notes


def number(value):
    try:
        result=Decimal(str(value)) if value is not None else None
        return result if result is None or result.is_finite() else None
    except (InvalidOperation,ValueError,TypeError):
        return None


def period_key(day, grouping):
    if grouping=='daily': return day.isoformat()
    if grouping=='weekly':
        year,week,_=day.isocalendar(); return f'{year}-W{week:02d}'
    if grouping=='monthly': return day.strftime('%Y-%m')
    if grouping=='yearly': return str(day.year)
    return 'custom'


def product_financial(payload, product):
    item=next((p for p in payload.get('products',[]) if p.get('product')==product),None)
    if not item: return {}
    output={key:item.get(key) for key in FINANCIAL}
    output['expected_net_profit']=item.get('expected_net_before_shared')
    output['pump_net_profit']=item.get('pump_net_before_shared')
    for prefix in ('expected','pump'):
        difference=number(item.get(prefix+'_shortage'))
        output[prefix+'_net_discrepancy']=difference
        output[prefix+'_shortages']=max(difference,Decimal('0')) if difference is not None else None
        output[prefix+'_excesses']=max(-difference,Decimal('0')) if difference is not None else None
    return output


def summary(values):
    known=[value for value in values if value is not None]
    subtotal=sum(known,Decimal('0')) if known else None
    complete=len(known)==len(values) and bool(values)
    return {'total':str(subtotal) if complete else None,
            'known_subtotal':str(subtotal) if subtotal is not None else None,
            'known_days':len(known),'expected_days':len(values),'complete':complete}


def sales_methods(payload, product):
    """Aggregate source-classified sales without assigning shared facts to products."""
    facts=payload.get('facts')
    if not isinstance(facts,list) or any(not isinstance(row,dict) or row.get('financial_effect') not in ('included','excluded') or not {'classification','amount','product','lineage_ambiguous'} <= row.keys() for row in facts):
        return {kind:None for kind in SALES}
    if payload.get('unresolved_fact_ids'):
        return {kind:None for kind in SALES}
    included=[row for row in facts if row.get('financial_effect') == 'included']
    if any(row.get('classification') == 'other' and number(row.get('amount')) != 0 for row in included):
        return {kind:None for kind in SALES}
    output={}
    for kind in SALES:
        if kind=='gross_cash_sales' and not any(row.get('classification')==kind for row in included):
            output[kind]=None
            continue
        rows=[row for row in included if row.get('classification')==kind and (not product or row.get('product') in ('',product))]
        if any(row.get('lineage_ambiguous') or (product and not row.get('product') and number(row.get('amount')) != 0) or number(row.get('amount')) is None for row in rows):
            output[kind]=None
        else:
            output[kind]=sum((number(row['amount']) for row in rows),Decimal('0'))
    return output


class PeriodReportView(APIView):
    permission_classes=[IsAuthenticated]

    def get(self,request):
        station=station_for(request.user,request=request,write=True)
        station_filter=request.query_params.get('station')
        if station_filter and station_filter != str(station.id): raise Http404
        start,end=query_date(request.query_params.get('start')),query_date(request.query_params.get('end'))
        group=request.query_params.get('group','daily')
        if group not in ('daily','weekly','monthly','yearly','custom'): raise serializers.ValidationError({'group':'Use daily, weekly, monthly, yearly or custom.'})
        maximum = 1830 if group in ('monthly','yearly','custom') else 366
        if end<start or (end-start).days>maximum: raise serializers.ValidationError({'end':f'Specify a range of at most {maximum+1} days for this grouping.'})
        product=request.query_params.get('product')
        if product and product not in ('PMS','AGO'): raise serializers.ValidationError({'product':'Use PMS or AGO.'})
        try: page=int(request.query_params.get('page','1'))
        except ValueError: raise serializers.ValidationError({'page':'Use a positive integer.'})
        if page<1: raise serializers.ValidationError({'page':'Use a positive integer.'})
        fresh = bool(station.operational_cutover)
        if fresh:
            start = max(start, station.operational_cutover)
        revisions={(r.day.trading_date,r.stage):r for r in official_revisions(station,include_unreviewed=True).filter(day__trading_date__range=(start,end)).select_related('day')}
        physical={r.trading_date:r for r in PhysicalCalculation.objects.filter(station=station,trading_date__range=(start,end),current=True)}
        financial={r.trading_date:r for r in FinancialCalculation.objects.filter(station=station,trading_date__range=(start,end),current=True)}
        allocated=dict(BankAllocation.objects.filter(deposit__station=station,deposit__current=True,deposit__voided=False,
                       trading_date__range=(start,end)).values_list('trading_date').annotate(total=Sum('amount'))) if not product else {}
        names=[f'financial.{key}' for key in FINANCIAL]+[f'physical.{key}' for key in PHYSICAL]+[f'sales.{key}' for key in SALES]
        if not product:
            names += [f'cash.{key}' for key in CASH]
            if not fresh:
                names += [f'banking.{key}' for key in BANK]
        history = {} if fresh else historical_days(station, start, end)
        legacy = legacy_days(station, start, end) if not product and not fresh else {}
        groups={}
        for day in inclusive_dates(start, end):
            key=period_key(day,group)
            bucket=groups.setdefault(key,{'start':day,'end':day,'days':0,'metrics':{name:[] for name in names},'missing_stage_dates':[], 'reading_impossible_dates':[], 'doubted':{}, 'projection':[]})
            bucket['end']=day; bucket['days']+=1
            op,fin=revisions.get((day,'operational')),revisions.get((day,'financial'))
            op_ok=bool(op and not op.needs_equipment_review and not op.needs_legacy_review)
            fin_ok=bool(fin and not fin.needs_equipment_review and not fin.needs_legacy_review)
            if not op_ok or not fin_ok: bucket['missing_stage_dates'].append(day.isoformat())
            p=physical.get(day); f=financial.get(day)
            if not p or not op_ok or p.revision_id!=op.id: p=None
            if (not f or (not op_ok and not fin_ok) or (fin and not fin_ok) or (op and not op_ok)
                    or f.financial_revision_id!=(fin.id if fin_ok else None)
                    or f.operational_revision_id!=(op.id if op_ok else None)
                    or f.physical_calculation_id!=(p.id if p else None)): f=None
            bucket['projection'].append(project_day(history.get(day, {}), p, f, product, legacy.get(day)))
            p_data=next((item for item in p.payload.get('products',[]) if item.get('product')==product),{}) if p and product else (p.payload.get('station_totals',{}) if p else {})
            doubted=bool(p and any(item.get('reading_impossible') for item in p.payload.get('products',[]) if not product or item.get('product')==product))
            if doubted: bucket['reading_impossible_dates'].append(day.isoformat())
            f_data=product_financial(f.payload,product) if f and product else (f.payload.get('station',{}) if f else {})
            for name in FINANCIAL: bucket['metrics']['financial.'+name].append(number(f_data.get(name)))
            if p and not raw_basis_applies(p.payload):
                # Never add figures worked out on different bases.
                p_data={**p_data,'raw_shortages':None,'raw_excesses':None}
            for name in PHYSICAL: bucket['metrics']['physical.'+name].append(number(p_data.get(name)))
            if doubted:
                for name in METER_BASED:
                    if bucket['metrics'][name][-1] is not None: bucket['doubted'].setdefault(name,[]).append(day.isoformat())
            methods=sales_methods(f.payload,product) if f and fin_ok else {}
            for name in SALES: bucket['metrics']['sales.'+name].append(methods.get(name))
            if not product:
                cash=f.payload.get('cash',{}) if f else {}
                for name in CASH: bucket['metrics']['cash.'+name].append(number(cash.get(name)))
                if fresh:
                    continue
                actual=allocated.get(day,Decimal('0'))
                expected=number(cash.get('expected_bank_deposit'))
                difference=expected-actual if expected is not None and expected>=0 else None
                bank={'allocated_deposits':actual,'outstanding':max(difference,Decimal('0')) if difference is not None else None,
                      'excess':max(-difference,Decimal('0')) if difference is not None else None,'discrepancy':difference}
                for name in BANK: bucket['metrics']['banking.'+name].append(number(bank.get(name)))
        output=[]
        for key,bucket in groups.items():
            metrics={name:{**summary(values),**({'reading_impossible_dates':bucket['doubted'][name]} if name in bucket['doubted'] else {})}
                     for name,values in bucket['metrics'].items()}
            if product:
                for method in ('expected','pump'):
                    metrics[f'financial.{method}_net_before_shared']=metrics.pop(f'financial.{method}_net_profit')
            output.append({'period':key,'start':bucket['start'],'end':bucket['end'],'days':bucket['days'],
                           'missing_stage_dates':bucket['missing_stage_dates'],
                           'reading_impossible_dates':bucket['reading_impossible_dates'],
                           'notes':period_notes(bucket),
                           'metrics':metrics,
                           **({'source_coverage': project_period(bucket['projection'], bucket['days'] * (1 if product else 2), bucket['days']),
                               **({'daily_sources': bucket['projection'][0]} if group == 'daily' else {})} if any(bucket['projection']) else {})})
        return Response({'station':station.id,'start':start,'end':end,'group':group,'product':product,
                         'product_profit_before_shared_expenses':bool(product), 'generated_at':timezone.now(),
                         'count':len(output),'page':page,'page_size':50,'results':output[(page-1)*50:page*50]})
