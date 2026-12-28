from decimal import Decimal
from zoneinfo import ZoneInfo
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from rest_framework.views import APIView
from ..models import PhysicalCalculation, StageReading, Tank, TankReading, User
from ..services.querysets import official_daily_entry_ids
from ..services.physical import calculate_day, capacity_for, threshold_for, with_current_thresholds
from ..services.stages import official_revisions
from .business_dates import BusinessDateField
from .foundation import lock_authorized_station, query_date, station_for


# Litres the tanks say should have been sold. A manager must not see expected sales.
EXPECTED_SALES = ('expected_sales_volume', 'adjusted_shortage', 'adjusted_within_tolerance')


def without_expected_sales(value):
    if isinstance(value, dict):
        return {key: without_expected_sales(item) for key, item in value.items() if key not in EXPECTED_SALES}
    return [without_expected_sales(item) for item in value] if isinstance(value, list) else value


def visible(request, value):
    return without_expected_sales(value) if request.user.role == User.Role.MANAGER else value


def detail(row):
    return {'id': row.id, 'trading_date': row.trading_date, 'revision': row.revision_id,
            'calculated_at': row.calculated_at, 'calculated_by': row.calculated_by_id,
            'current': row.current, 'invalidated_at': row.invalidated_at,
            'invalidation_reason': row.invalidation_reason, **with_current_thresholds(row)}


class PhysicalView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, trading_date):
        station, day = station_for(request.user, request=request, review=True), query_date(trading_date)
        rows = PhysicalCalculation.objects.filter(station=station, trading_date=day).order_by('-id')
        if request.query_params.get('history') == 'true':
            return Response([visible(request, detail(row)) for row in rows])
        row = rows.filter(current=True).first()
        if row:
            return Response(visible(request, detail(row)))
        submitted = official_revisions(station).filter(stage='operational', day__trading_date=day).exists()
        return Response({'trading_date': day, 'status': 'unavailable', 'totals_complete': False,
                         'reason': 'Physical calculation has not been run or was invalidated.' if submitted else 'No reviewed official operational submission.'})

    def post(self, request, trading_date):
        station, day = station_for(request.user, request=request), query_date(trading_date)
        try:
            row, created = calculate_day(station, day, request.user)
        except ValueError as exc:
            raise ValidationError({'detail': str(exc)})
        return Response(visible(request, detail(row)), status=201 if created else 200)


class InventoryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        station = station_for(request.user, request=request, review=True)
        today = timezone.localdate(timezone=ZoneInfo('Africa/Lagos'))
        official = official_revisions(station).filter(stage='operational', day__trading_date__lte=today)
        superseded = official_revisions(station, include_unreviewed=True).filter(stage='operational').values('day__trading_date')
        output = []
        for tank in Tank.objects.filter(station=station).order_by('id'):
            reading = StageReading.objects.filter(tank=tank, revision__in=official).select_related('revision__day').order_by('-revision__day__trading_date', '-id').first()
            legacy = None if station.operational_cutover else (TankReading.objects.filter(tank=tank, daily_entry_id__in=official_daily_entry_ids(station), daily_entry__entry_date__lte=today)
                      .exclude(daily_entry__entry_date__in=superseded).select_related('daily_entry')
                      .order_by('-daily_entry__entry_date', '-id').first())
            use_legacy = bool(legacy and (not reading or legacy.daily_entry.entry_date > reading.revision.day.trading_date))
            closing = legacy.closing_reading if use_legacy else (reading.closing if reading else None)
            day = legacy.daily_entry.entry_date if use_legacy else (reading.revision.day.trading_date if reading else None)
            calc = PhysicalCalculation.objects.filter(station=station, trading_date=day, revision_id=reading.revision_id, current=True).first() if reading and not use_legacy else None
            component = next((x for x in calc.payload['tank_groups'] if x['tank'] == tank.id), None) if calc else None
            historical_capacity, capacity_known, _, _, _ = capacity_for(reading.revision, tank) if reading and not use_legacy else (None, False, None, None, False)
            historical_threshold, threshold_snapshot, threshold_attestation = threshold_for(station, tank, day, reading.revision.equipment_snapshot if reading and not use_legacy else None) if day else (None, None, None)
            movement_reasons = []
            if calc and not calc.payload.get('totals_complete'):
                movement_reasons = calc.payload.get('reasons', []) + (component.get('reasons', []) if component else [])
                if not movement_reasons:
                    movement_reasons = ['Another tank or equipment component has an incomplete physical calculation.']
            elif not calc:
                movement_reasons = ['Physical calculation is unavailable.']
            current_capacity_valid = tank.capacity is not None and tank.capacity.is_finite() and tank.capacity > 0
            output.append({'tank': tank.id, 'product': tank.product_type, 'active': tank.active,
                           'closing_stock': str(closing) if closing is not None else None,
                           'trading_date': day, 'source_stage_reading': reading.id if reading and not use_legacy else None,
                           'source_legacy_reading': legacy.id if use_legacy else None, 'age_days': (today-day).days if day else None,
                           'fresh': day == today if day else None, 'capacity': str(tank.capacity) if current_capacity_valid else None,
                           'current_capacity_invalid': tank.capacity is not None and not current_capacity_valid,
                           'low_stock_threshold': str(historical_threshold) if historical_threshold is not None else None,
                           'current_low_stock_threshold': str(tank.low_stock_threshold) if tank.low_stock_threshold is not None else None,
                           'threshold_snapshot': threshold_snapshot.id if threshold_snapshot else None,
                           'threshold_attestation': threshold_attestation.id if threshold_attestation else None,
                           'low_stock_assessment_reason': 'Historical low-stock threshold is unknown.' if historical_threshold is None else None,
                           'low_stock': closing <= historical_threshold if closing is not None and historical_threshold is not None else None,
                           'historical_capacity': str(historical_capacity) if historical_capacity is not None else None,
                           'historical_capacity_known': capacity_known,
                           'capacity_exceeded': closing > historical_capacity if closing is not None and historical_capacity is not None else None,
                           'capacity_utilisation': str(closing/tank.capacity) if closing is not None and current_capacity_valid else None,
                           'physical_result': visible(request, component),
                           'movement_totals_complete': bool(calc and calc.payload.get('totals_complete') and component and component['status'] == 'available'),
                           'movement_incomplete_reasons': movement_reasons})
        products = []
        for name in sorted({item['product'] for item in output if item['active']}):
            group = [item for item in output if item['active'] and item['product'] == name]
            dates = {item['trading_date'] for item in group}
            complete = bool(group) and None not in dates and len(dates) == 1
            calculated = complete and all(item['movement_totals_complete'] for item in group)
            capacity = sum((Decimal(item['capacity']) for item in group), Decimal('0')) if all(item['capacity'] is not None for item in group) else None
            threshold = sum((Decimal(item['low_stock_threshold']) for item in group), Decimal('0')) if all(item['low_stock_threshold'] is not None for item in group) else None
            closing = sum((Decimal(item['closing_stock']) for item in group), Decimal('0')) if complete else None
            products.append({'product': name, 'tanks': [item['tank'] for item in group],
                             'trading_date': next(iter(dates)) if complete else None,
                             'totals_complete': complete, 'movement_totals_complete': calculated,
                             'movement_incomplete_reasons': (list(dict.fromkeys(reason for item in group for reason in item['movement_incomplete_reasons'])) or ['Tank readings are missing or have different dates.']) if not calculated else [],
                             'closing_stock': str(closing) if closing is not None else None,
                             'capacity': str(capacity) if capacity is not None else None,
                             'low_stock_threshold': str(threshold) if threshold is not None else None,
                             'capacity_utilisation': str(closing/capacity) if closing is not None and capacity else None,
                             **{name: str(sum((Decimal(item['physical_result'][key]) for item in group), Decimal('0'))) if calculated else None
                                for name, key in [('opening_stock', 'opening'), ('delivered', 'delivered'),
                                                  ('stock_depletion', 'tank_movement'), ('non_sales_consumed', 'non_sales_consumed')]},
                             'reason': None if complete else 'Tank readings are missing or have different dates.'})
        product_dates = {item['trading_date'] for item in products}
        complete = bool(products) and all(item['totals_complete'] for item in products) and len(product_dates) == 1
        movements_complete = complete and all(item['movement_totals_complete'] for item in products)
        return Response({'tanks': output, 'products': products, 'as_of': today, 'totals_complete': complete,
                         'movement_totals_complete': movements_complete,
                         'movement_incomplete_reasons': (list(dict.fromkeys(reason for item in products for reason in item['movement_incomplete_reasons'])) or ['Product readings are missing or have different dates.']) if not movements_complete else [],
                         'trading_date': next(iter(product_dates)) if complete else None,
                         'closing_stock': str(sum((Decimal(item['closing_stock']) for item in products), Decimal('0'))) if complete else None,
                         **{key: str(sum((Decimal(item[key]) for item in products), Decimal('0'))) if movements_complete else None
                            for key in ('opening_stock', 'delivered', 'stock_depletion', 'non_sales_consumed')},
                         **{key: str(sum((Decimal(item[key]) for item in products), Decimal('0'))) if products and all(item[key] is not None for item in products) else None
                            for key in ('capacity', 'low_stock_threshold')},
                         'reason': None if complete else 'Product readings are missing or have different dates.'})


class CapacityAttestationView(APIView):
    """Owner verification is exact-date, append-only and station locked."""
    permission_classes = [IsAuthenticated]

    def get(self, request, tank_id):
        from django.http import Http404
        from ..models import TankCapacityAttestation
        station = station_for(request.user, request=request)
        if not Tank.objects.filter(pk=tank_id, station=station).exists():
            raise Http404
        return Response(list(TankCapacityAttestation.objects.filter(tank_id=tank_id).order_by('-id').values(
            'id', 'trading_date', 'capacity', 'legacy_invalid_capacity', 'reason', 'recorded_by_id', 'recorded_at', 'supersedes_id')))

    def post(self, request, tank_id):
        from django.db import transaction
        from django.http import Http404
        from rest_framework import serializers
        from ..models import TankCapacityAttestation
        from ..services.physical import invalidate
        station = station_for(request.user, request=request, write=True)
        class Input(serializers.Serializer):
            trading_date = BusinessDateField()
            capacity = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.01'))
            reason = serializers.CharField(allow_blank=False, trim_whitespace=True)
            expected_revision = serializers.IntegerField(min_value=1, allow_null=True, required=False)
        data = Input(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        with transaction.atomic():
            lock_authorized_station(request, station)
            from ..services.month_closure import require_open
            require_open(station, values['trading_date'], onward=True)
            tank = Tank.objects.filter(pk=tank_id, station=station).first()
            if not tank:
                raise Http404
            latest = TankCapacityAttestation.objects.filter(tank=tank, trading_date=values['trading_date']).order_by('-id').first()
            if values.get('expected_revision') != (latest.pk if latest else None):
                raise ValidationError({'expected_revision': 'Capacity attestation changed; reload before editing.'})
            obj = TankCapacityAttestation.objects.create(tank=tank, trading_date=values['trading_date'], capacity=values['capacity'], reason=values['reason'], recorded_by=request.user, supersedes=latest)
            invalidate(station, values['trading_date'], f'Invalidated by capacity attestation {obj.pk}.')
        return Response({'id': obj.pk, 'tank': tank.pk, 'trading_date': obj.trading_date,
                         'capacity': str(obj.capacity), 'reason': obj.reason, 'recorded_by': obj.recorded_by_id,
                         'recorded_at': obj.recorded_at, 'supersedes': obj.supersedes_id}, status=201)


class ThresholdAttestationView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, tank_id):
        from django.http import Http404
        from ..models import TankThresholdAttestation
        station = station_for(request.user, request=request)
        if not Tank.objects.filter(pk=tank_id, station=station).exists():
            raise Http404
        return Response(list(TankThresholdAttestation.objects.filter(tank_id=tank_id).order_by('-id').values(
            'id', 'trading_date', 'threshold', 'reason', 'recorded_by_id', 'recorded_at', 'supersedes_id')))

    def post(self, request, tank_id):
        from django.db import transaction
        from django.http import Http404
        from rest_framework import serializers
        from ..models import TankThresholdAttestation
        from ..services.alerts import schedule_refresh
        station = station_for(request.user, request=request, write=True)
        class Input(serializers.Serializer):
            trading_date = BusinessDateField()
            threshold = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0)
            reason = serializers.CharField(allow_blank=False, trim_whitespace=True)
            expected_revision = serializers.IntegerField(min_value=1, allow_null=True, required=False)
        data = Input(data=request.data); data.is_valid(raise_exception=True)
        values = data.validated_data
        with transaction.atomic():
            lock_authorized_station(request, station)
            from ..services.month_closure import require_open
            require_open(station, values['trading_date'], onward=True)
            tank = Tank.objects.filter(pk=tank_id, station=station).first()
            if not tank: raise Http404
            latest = TankThresholdAttestation.objects.filter(tank=tank, trading_date=values['trading_date']).order_by('-id').first()
            if values.get('expected_revision') != (latest.pk if latest else None):
                raise ValidationError({'expected_revision': 'Threshold attestation changed; reload before editing.'})
            obj = TankThresholdAttestation.objects.create(tank=tank, trading_date=values['trading_date'], threshold=values['threshold'], reason=values['reason'], recorded_by=request.user, supersedes=latest)
            # The limit only drives the low-stock warning, so every saved result still holds.
            schedule_refresh(station.id, values['trading_date'])
        return Response({'id': obj.pk, 'tank': tank.pk, 'trading_date': obj.trading_date, 'threshold': str(obj.threshold), 'reason': obj.reason, 'recorded_by': obj.recorded_by_id, 'recorded_at': obj.recorded_at, 'supersedes': obj.supersedes_id}, status=201)
