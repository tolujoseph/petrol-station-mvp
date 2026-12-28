"""Owner daily oversight, preserving unavailable and unreviewed states."""
from datetime import timedelta
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..models import FinancialCalculation, PhysicalCalculation, TradingDay
from ..services.attention import day_attention, load_context
from ..services.stages import official_revisions
from .banking import reconciliation
from .business_dates import inclusive_dates
from .foundation import query_date, station_for
from .historical_projection import historical_days, legacy_days, project_day
from .stages import stage_status, submission_deadline


class DailyOversightView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        station = station_for(request.user, request=request, write=True)
        start = query_date(request.query_params.get('start'))
        end = query_date(request.query_params.get('end'))
        if start > end or (end - start).days > 366:
            raise serializers.ValidationError({'end': 'Specify a range of at most 367 days.'})
        product = request.query_params.get('product')
        if product and product not in ('PMS', 'AGO'):
            raise serializers.ValidationError({'product': 'Use PMS or AGO.'})
        try:
            page = int(request.query_params.get('page', '1'))
        except ValueError:
            raise serializers.ValidationError({'page': 'Use a positive integer.'})
        if page < 1: raise serializers.ValidationError({'page': 'Use a positive integer.'})
        if station.operational_cutover:
            start = max(start, station.operational_cutover)
        count = max(0, (end - start).days + 1)
        offset = (page - 1) * 31
        if offset >= count:
            return Response({'station': station.id, 'start': start, 'end': end, 'product': product,
                             'count': count, 'page': page, 'page_size': 31,
                             'generated_at': timezone.now(), 'results': []})
        first = start + timedelta(days=offset)
        last = start + timedelta(days=min(count - 1, offset + 30))
        days = {d.trading_date: d for d in TradingDay.objects.filter(station=station, trading_date__range=(first, last))}
        revisions = {(r.day.trading_date, r.stage): r for r in official_revisions(station, include_unreviewed=True).filter(day__trading_date__range=(first, last)).select_related('day')}
        physical = {r.trading_date: r for r in PhysicalCalculation.objects.filter(station=station, trading_date__range=(first, last), current=True)}
        financial = {r.trading_date: r for r in FinancialCalculation.objects.filter(station=station, trading_date__range=(first, last), current=True)}
        historical = {} if station.operational_cutover else historical_days(station, first, last)
        legacy = legacy_days(station, first, last) if not product and not station.operational_cutover else {}
        context = load_context(station, first, last)
        result = []
        for day in inclusive_dates(first, last):
            op, fin = revisions.get((day, 'operational')), revisions.get((day, 'financial'))
            state = {}
            for stage in ('operational', 'financial'):
                state[stage] = stage_status(days[day], stage) if day in days else {'state': 'missing', 'overdue': timezone.now() > submission_deadline(day), 'official_revision': None, 'draft_revision': None}
            p, f = physical.get(day), financial.get(day)
            if p and (not op or p.revision_id != op.id or state['operational']['state'] != 'submitted'): p = None
            if f and (f.financial_revision_id != (fin.id if fin else None) or f.operational_revision_id != (op.id if op else None) or f.physical_calculation_id != (p.id if p else None) or (op and state['operational']['state'] != 'submitted') or (fin and state['financial']['state'] != 'submitted')): f = None
            def output(row):
                if not row: return {'status': 'unavailable', 'result': None}
                payload = row.payload
                if product:
                    return {'status': payload.get('status'), 'id': row.id, 'calculated_at': row.calculated_at,
                            'result': {'products': [item for item in payload.get('products', []) if item.get('product') == product], 'station_totals_omitted': True}}
                return {'status': payload.get('status'), 'id': row.id, 'calculated_at': row.calculated_at, 'result': payload}
            # Shared banking obligations are not apportioned to products.
            bank = None if product or station.operational_cutover else reconciliation(station, day)[0]
            if bank is not None and f is None and bank['financial_calculation'] is not None:
                bank.update(financial_calculation=None, expected_deposit=None, outstanding=None,
                            excess=None, discrepancy=None, status='unavailable',
                            reason='Financial calculation does not match the current reviewed submissions.')
            attention = day_attention(day, state, {'operational': op, 'financial': fin}, p, f, context, product)
            result.append({'trading_date': day, 'stages': state, 'attention': attention, 'physical': output(p), 'financial': output(f), 'banking': bank, 'historical_products': [code for code in historical.get(day, {}) if not product or code == product],
                           'reconciliation_sources': project_day(historical.get(day, {}), p, f, product, legacy.get(day))})
        return Response({'station': station.id, 'start': start, 'end': end, 'product': product, 'count': count,
                         'page': page, 'page_size': 31, 'generated_at': timezone.now(), 'results': result})
