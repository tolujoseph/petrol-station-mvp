"""Independent test observations; never inputs to pump, stock or financial results."""
from decimal import Decimal

from django.db import transaction
from django.http import Http404
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import DispenserMeasurement, Nozzle
from ..services.month_closure import require_open
from .business_dates import query_date
from .foundation import lock_authorized_station, station_for


class MeasurementInput(serializers.Serializer):
    nozzle = serializers.IntegerField(min_value=1)
    indicated_litres = serializers.DecimalField(max_digits=12, decimal_places=3, min_value=Decimal('0.001'))
    measured_litres = serializers.DecimalField(max_digits=12, decimal_places=3, min_value=Decimal('0'))
    reference = serializers.CharField(max_length=240, trim_whitespace=True)


def detail(row):
    return {
        'id': row.pk, 'nozzle': row.nozzle_id, 'trading_date': row.trading_date,
        'indicated_litres': str(row.indicated_litres), 'measured_litres': str(row.measured_litres),
        'measured_minus_indicated_litres': str(row.measured_litres - row.indicated_litres),
        'reference': row.reference, 'verified_by': row.verified_by_id, 'verified_at': row.verified_at,
    }


class DispenserMeasurementView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, trading_date):
        station = station_for(request.user, request=request)
        day = query_date(trading_date)
        if not station.operational_cutover or day < station.operational_cutover:
            raise Http404
        rows = DispenserMeasurement.objects.filter(nozzle__pump__station=station, trading_date=day).order_by('id')
        return Response([detail(row) for row in rows])

    def post(self, request, trading_date):
        station = station_for(request.user, request=request, write=True)
        day = query_date(trading_date)
        form = MeasurementInput(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        with transaction.atomic():
            station = lock_authorized_station(request, station, write=True)
            if not station.operational_cutover or day < station.operational_cutover:
                raise Http404
            require_open(station, day)
            nozzle = Nozzle.objects.filter(pk=data['nozzle'], pump__station=station).first()
            if nozzle is None:
                raise Http404
            row, created = DispenserMeasurement.objects.get_or_create(
                nozzle=nozzle, trading_date=day, reference=data['reference'],
                defaults={'indicated_litres': data['indicated_litres'], 'measured_litres': data['measured_litres'],
                          'verified_by': request.user},
            )
            if not created and (row.indicated_litres != data['indicated_litres']
                                or row.measured_litres != data['measured_litres']):
                raise serializers.ValidationError({'reference': 'This test reference already has a recorded observation.'})
        return Response(detail(row), status=201 if created else 200)
