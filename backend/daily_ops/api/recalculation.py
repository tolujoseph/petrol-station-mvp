"""Explicit bounded, station-scoped retries in dependency order."""
import logging
from django.db import transaction
from django.http import Http404
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..services.stages import official_revisions
from ..services.physical import calculate_day as physical_day
from ..services.financial import calculate_day as financial_day
from ..models import RecalculationObligation
from ..services.month_closure import ClosedAccountingMonth, closed_months, require_open
from .business_dates import BusinessDateField, inclusive_dates
from .foundation import lock_authorized_station, station_for

logger = logging.getLogger(__name__)


class RangeInput(serializers.Serializer):
    start = BusinessDateField()
    end = BusinessDateField()

    def validate(self, data):
        if data['end'] < data['start'] or (data['end'] - data['start']).days > 30:
            raise serializers.ValidationError('Specify a range of at most 31 days.')
        return data


def calculate_date(request, station, day):
    unavailable = {'status': 'unavailable', 'reason': 'No reviewed submission.'}
    result = {'trading_date': day, 'physical': unavailable.copy(), 'financial': unavailable.copy()}
    try:
        with transaction.atomic():
            station = lock_authorized_station(request, station, write=True)
            require_open(station, day)
            stages = set(official_revisions(station).filter(day__trading_date=day)
                         .values_list('stage', flat=True))
            for stage, calculate in [('physical', physical_day), ('financial', financial_day)]:
                if not stages or (stage == 'physical' and 'operational' not in stages):
                    continue
                try:
                    calc, created = calculate(station, day, request.user)
                except (Http404, ClosedAccountingMonth):
                    raise
                except Exception:
                    logger.exception('%s recalculation failed for station %s date %s', stage, station.id, day)
                    result[stage] = {'status': 'failed', 'reason': 'Calculation failed; retry later.'}
                    if stage == 'physical':
                        result['financial']['reason'] = 'Physical calculation failed; retry dependencies first.'
                        break
                else:
                    result[stage] = {'status': calc.status, 'id': calc.id, 'created': created,
                                     'reasons': calc.payload.get('reasons', [])}
    except ClosedAccountingMonth as exc:
        blocked = {'status': 'blocked_closed_period', 'reason': str(exc.detail)}
        result.update(physical=blocked, financial=blocked.copy())
    return result


class RecalculationRangeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        station = station_for(request.user, request=request, write=True)
        closed = closed_months(station)
        rows = RecalculationObligation.objects.filter(station=station).order_by('-trading_date', 'stage')[:500]
        return Response([
            {**row, 'period_closed': row['trading_date'].replace(day=1) in closed}
            for row in rows.values('trading_date', 'stage', 'status', 'reason', 'result_id', 'attempts',
                                   'last_actor_id', 'updated_at')
        ])

    def post(self, request):
        station = station_for(request.user, request=request, write=True)
        inp = RangeInput(data=request.data)
        inp.is_valid(raise_exception=True)
        start, end = inp.validated_data['start'], inp.validated_data['end']
        rows = [calculate_date(request, station, day) for day in inclusive_dates(start, end)]
        return Response({'start': start, 'end': end, 'results': rows})
