"""Owner-only, reasoned station accounting-month state changes."""
import calendar
import hashlib
import json
from datetime import date
from django.db import transaction
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..models import AccountingMonthEvent, FinancialCalculation, PhysicalCalculation
from ..services.stages import official_revisions
from .business_dates import inclusive_dates, RANGE_ERROR, MIN_BUSINESS_DATE, MAX_BUSINESS_DATE
from .foundation import lock_authorized_station, station_for


def month_date(value):
    try:
        if len(value) != 7 or value[4] != '-': raise ValueError
        month = date(int(value[:4]), int(value[5:]), 1)
    except (ValueError, TypeError, IndexError):
        raise serializers.ValidationError({'month': 'Use YYYY-MM.'}) from None
    if not MIN_BUSINESS_DATE <= month <= MAX_BUSINESS_DATE:
        raise serializers.ValidationError({'month': RANGE_ERROR})
    return month


def inspection(station, month):
    from decimal import Decimal
    from .banking import reconciliation
    from .financial import pending_reviews
    end = date(month.year, month.month, calendar.monthrange(month.year, month.month)[1])
    revisions = {(r.day.trading_date, r.stage):r for r in official_revisions(station, include_unreviewed=True).filter(day__trading_date__range=(month,end)).select_related('day')}
    physical = {r.trading_date:r for r in PhysicalCalculation.objects.filter(station=station, trading_date__range=(month,end), current=True)}
    financial = {r.trading_date:r for r in FinancialCalculation.objects.filter(station=station, trading_date__range=(month,end), current=True)}
    outstanding, incomplete, discrepancies = [], [], []
    for day in inclusive_dates(max(month, station.operational_cutover or month), end):
        op, fin = revisions.get((day,'operational')), revisions.get((day,'financial'))
        for stage, rev in [('operational',op),('financial',fin)]:
            if not rev or rev.needs_equipment_review or rev.needs_legacy_review:
                outstanding.append({'trading_date':day.isoformat(),'stage':stage,'reason':'Missing or requires review.'})
        p, f = physical.get(day), financial.get(day)
        if op and (not p or p.revision_id != op.id or p.status != 'available'):
            incomplete.append({'trading_date':day.isoformat(),'calculation':'physical'})
        if fin and (not f or f.financial_revision_id != fin.id or f.operational_revision_id != (op.id if op else None) or f.physical_calculation_id != (p.id if p and op and p.revision_id == op.id else None) or f.status != 'available'):
            incomplete.append({'trading_date':day.isoformat(),'calculation':'financial'})
        if p and op and p.revision_id == op.id:
            for tank in p.payload.get('tank_groups',[]):
                if tank.get('raw_within_tolerance') is False or tank.get('adjusted_within_tolerance') is False:
                    discrepancies.append({'trading_date':day.isoformat(),'type':'physical','tank':tank.get('tank')})
            for delivery in p.payload.get('deliveries',[]):
                if delivery.get('discrepancy') is True or delivery.get('attribution_valid') is False:
                    discrepancies.append({'trading_date':day.isoformat(),'type':'delivery','delivery':delivery.get('id')})
        if f and fin and f.financial_revision_id == fin.id:
            for product in f.payload.get('products',[]):
                if product.get('expected_within_tolerance') is False or product.get('pump_within_tolerance') is False:
                    discrepancies.append({'trading_date':day.isoformat(),'type':'financial','product':product.get('product')})
            net = f.payload.get('station',{}).get('pump_net_discrepancy')
            if net is not None and Decimal(str(net)) != 0 and all(p.get('pump_shortage') is None for p in f.payload.get('products',[])):
                discrepancies.append({'trading_date':day.isoformat(),'type':'financial','level':'station','net':True})
            cash = f.payload.get('cash',{}).get('cash_discrepancy')
            if cash is not None and Decimal(str(cash)) != 0:
                discrepancies.append({'trading_date':day.isoformat(),'type':'cash'})
            if not station.operational_cutover:
                bank, _ = reconciliation(station, day)
                if bank['discrepancy'] is not None and Decimal(bank['discrepancy']) != 0:
                    discrepancies.append({'trading_date':day.isoformat(),'type':'banking'})
        for review in pending_reviews(station, day):
            discrepancies.append({'trading_date':day.isoformat(),'type':'financial_review','review':review['id']})
    return {'outstanding_submissions':outstanding,'incomplete_calculations':incomplete,'discrepancies':discrepancies,
            'complete':not (outstanding or incomplete or discrepancies)}


class MonthAction(serializers.Serializer):
    action = serializers.ChoiceField(choices=['close','reopen'])
    reason = serializers.CharField(allow_blank=False, trim_whitespace=True)
    idempotency_key = serializers.UUIDField()
    allow_incomplete = serializers.BooleanField(default=False)


class MonthClosureView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, month):
        station, month = station_for(request.user, request=request, write=True), month_date(month)
        last = AccountingMonthEvent.objects.filter(station=station,month=month).order_by('-id').first()
        events = AccountingMonthEvent.objects.filter(station=station,month=month).order_by('-id').values('id','action','reason','actor_id','recorded_at','conditions')
        return Response({'month':month.isoformat()[:7], 'closed':bool(last and last.action=='close'),
                         'closure_disabled': bool(station.operational_cutover), 'inspection':inspection(station,month), 'events':list(events)})

    def post(self, request, month):
        station, month = station_for(request.user, request=request, write=True), month_date(month)
        form=MonthAction(data=request.data); form.is_valid(raise_exception=True)
        data=form.validated_data
        fingerprint=hashlib.sha256(json.dumps({'month':month.isoformat(),'action':data['action'],'reason':data['reason'],'allow_incomplete':data['allow_incomplete']},sort_keys=True,separators=(',',':')).encode()).hexdigest()
        with transaction.atomic():
            station = lock_authorized_station(request, station, write=True)
            if station.operational_cutover and data['action'] == 'close':
                raise serializers.ValidationError({'action': 'Month closure is disabled for the pilot.'})
            existing=AccountingMonthEvent.objects.filter(station=station,request_key=data['idempotency_key']).first()
            if existing:
                if existing.actor_id != request.user.id or existing.fingerprint != fingerprint:
                    raise serializers.ValidationError({'idempotency_key':'Key belongs to another request or actor.'})
                return Response({'id':existing.id,'action':existing.action,'replayed':True})
            last=AccountingMonthEvent.objects.filter(station=station,month=month).order_by('-id').first()
            is_closed=bool(last and last.action=='close')
            if (data['action']=='close' and is_closed) or (data['action']=='reopen' and not is_closed):
                raise serializers.ValidationError({'action':'Month already has the requested state.'})
            conditions=inspection(station,month) if data['action']=='close' else {}
            if data['action']=='close' and not conditions['complete'] and not data['allow_incomplete']:
                raise serializers.ValidationError({'allow_incomplete':'Review the inspection and explicitly acknowledge incomplete conditions.'})
            event=AccountingMonthEvent.objects.create(station=station,month=month,action=data['action'],reason=data['reason'],actor=request.user,request_key=data['idempotency_key'],fingerprint=fingerprint,conditions=conditions)
        return Response({'id':event.id,'action':event.action,'replayed':False},status=201)
