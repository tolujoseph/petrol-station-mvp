"""Explicit bounded, station-scoped retries in dependency order."""
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..models import RecalculationObligation
from ..services.month_closure import closed_months
from ..services.processing import process_day
from .business_dates import BusinessDateField, inclusive_dates
from .foundation import station_for


class RangeInput(serializers.Serializer):
    start = BusinessDateField()
    end = BusinessDateField()

    def validate(self, data):
        if data['end'] < data['start'] or (data['end'] - data['start']).days > 30:
            raise serializers.ValidationError('Specify a range of at most 31 days.')
        return data


def calculate_date(request, station, day):
    return {'trading_date': day, **process_day(station, day, request.user, owner_only=True)}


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
