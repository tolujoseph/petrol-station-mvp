"""Station-scoped milestone-one configuration endpoints."""
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .business_dates import BusinessDateField, query_date

from ..models import (DailyEntry, Nozzle, ProductPrice, ProductReconciliationSettings,
                      Pump, PumpTankMapping, Station, Tank, User, VerifiedOpening)


def station_for(user, write=False, request=None, review=False):
    from ..services.access import can_access_station
    station = user.station
    if request is not None and request.headers.get('X-Station-ID') is not None:
        try:
            station_id = int(request.headers['X-Station-ID'])
        except (TypeError, ValueError):
            raise Http404
        station = Station.objects.select_related('organization').filter(pk=station_id).first()
    elif request is None:
        station = getattr(user, '_request_station', None) or station
    if not can_access_station(user, station):
        raise Http404
    if user.role == User.Role.SUPERVISOR and not review:
        raise Http404
    if write and user.role != User.Role.OWNER:
        raise Http404
    return station



def viewer_station(request):
    """Owners and reviewers may read a station's daily figures. Managers may not."""
    station = station_for(request.user, request=request, review=True)
    if request.user.role not in (User.Role.OWNER, User.Role.SUPERVISOR):
        raise Http404
    return station


def lock_authorized_station(request, station, *, write=False, review=False):
    from ..services.access import lock_station_for_actor
    return lock_station_for_actor(station, request.user, owner_only=write, allow_supervisor=review)


def protect_results(station, day, include_physical=True):
    # An owner changes calculated history only through a reasoned correction.
    from ..models import StageRevision
    legacy_affected = DailyEntry.objects.filter(station=station, status=DailyEntry.Status.SUBMITTED,
                                                entry_date__gte=day, result__isnull=False).exists()
    stages_affected = StageRevision.objects.filter(day__station=station, day__trading_date__gte=day, status='submitted', calculation_status='available').exists()
    from ..models import PhysicalCalculation
    physical_affected = include_physical and PhysicalCalculation.objects.filter(station=station, trading_date__gte=day, current=True, status='available').exists()
    if legacy_affected or stages_affected or physical_affected:
        raise ValidationError({'effective_from': 'Calculated results on or after this date would change. An owner can make this correction by giving a reason.'})


def recalculate_from(station, day, actor):
    """Recalculate days invalidated by a saved configuration change, within a bound.

    The change is already committed, so a failure only leaves days pending.
    """
    import logging
    from ..services.processing import calculation_failed, outstanding_dates, process_outstanding
    results = []
    try:
        results, _ = process_outstanding(station, actor, start=day)
    except Exception:
        logging.getLogger(__name__).exception('Recalculation after a configuration change failed for station %s from %s', station.pk, day)
    return {'calculated': [row['trading_date'] for row in results if not calculation_failed(row)], 'pending': list(outstanding_dates(station, start=day))}


def check_model(obj):
    try:
        obj.full_clean()
    except DjangoValidationError as exc:
        raise ValidationError(exc.message_dict)


class TankInput(serializers.ModelSerializer):
    class Meta:
        model = Tank
        fields = ('id', 'identifier', 'label', 'product_type', 'active', 'capacity', 'low_stock_threshold')
        read_only_fields = ('id',)


class PumpInput(serializers.ModelSerializer):
    tank = serializers.IntegerField(source='tank_id', required=False, allow_null=True)
    mapping_reason = serializers.CharField(write_only=True, required=False, allow_blank=True)
    mapping_expected_revision = serializers.IntegerField(write_only=True, required=False, min_value=1)
    class Meta:
        model = Pump
        fields = ('id', 'identifier', 'label', 'product_type', 'active', 'tank', 'mapping_reason', 'mapping_expected_revision')
        read_only_fields = ('id',)


class NozzleInput(serializers.ModelSerializer):
    pump = serializers.IntegerField(source='pump_id')
    class Meta:
        model = Nozzle
        fields = ('id', 'label', 'active', 'pump')
        read_only_fields = ('id',)


class EquipmentView(APIView):
    permission_classes = [IsAuthenticated]
    types = {'tanks': (Tank, TankInput), 'pumps': (Pump, PumpInput), 'nozzles': (Nozzle, NozzleInput)}

    def get(self, request, kind, pk=None):
        station = station_for(request.user, request=request, review=True)
        if kind not in self.types:
            raise Http404
        model, serializer = self.types[kind]
        qs = model.objects.filter(**({'pump__station': station} if kind == 'nozzles' else {'station': station}))
        if pk is not None:
            obj = qs.filter(pk=pk).first()
            if obj is None:
                raise Http404
            return Response(serializer(obj).data)
        return Response(serializer(qs.order_by('id'), many=True).data)

    def post(self, request, kind):
        return self.write(request, kind)

    def patch(self, request, kind, pk):
        return self.write(request, kind, pk)

    def write(self, request, kind, pk=None):
        station = station_for(request.user, request=request, write=True)
        if kind not in self.types:
            raise Http404
        model, serializer_class = self.types[kind]
        with transaction.atomic():
            lock_authorized_station(request, station)
            qs = model.objects.filter(**({'pump__station': station} if kind == 'nozzles' else {'station': station}))
            obj = qs.filter(pk=pk).first() if pk else None
            if pk and obj is None:
                raise Http404
            serializer = serializer_class(obj, data=request.data, partial=bool(pk))
            serializer.is_valid(raise_exception=True)
            data = dict(serializer.validated_data)
            if obj and any(k in data and data[k] != getattr(obj, k) for k in ('product_type',)):
                raise ValidationError({'product_type': 'Product cannot be changed; deactivate equipment and create a replacement.'})
            if kind == 'nozzles':
                pump_id = data.pop('pump_id', obj.pump_id if obj else None)
                pump = Pump.objects.filter(pk=pump_id, station=station, active=True).first()
                if not pump or (obj and pump.pk != obj.pump_id):
                    raise ValidationError({'pump': 'Choose the original active pump in your station.'})
                data['pump'] = pump
                duplicate = qs.filter(pump=pump, label=data.get('label', obj.label if obj else None))
            else:
                data['station'] = station
                duplicate = qs.filter(label=data.get('label', obj.label if obj else None))
                if obj is None:
                    data['identifier'] = data.get('identifier') or data.get('label')
                elif obj.identifier and 'identifier' in data and data['identifier'] != obj.identifier:
                    raise ValidationError({'identifier': 'Assigned identifiers cannot be changed.'})
                elif 'identifier' in data and not data['identifier']:
                    raise ValidationError({'identifier': 'Supply a non-empty identifier.'})
            from ..models import StageRevision
            equipment_day = timezone.localdate(timezone=ZoneInfo('Africa/Lagos'))
            from ..services.month_closure import require_open
            require_open(station, equipment_day, onward=True)
            if StageRevision.objects.filter(day__station=station, day__trading_date__gte=equipment_day, status='submitted').exists():
                raise ValidationError({'detail': 'Equipment changes affecting submitted stages require historical review.'})
            if obj is None and duplicate.exists():
                raise ValidationError({'label': 'This identifier is already in use.'})
            if obj and 'label' in data and data['label'] != obj.label:
                raise ValidationError({'label': 'Identifiers cannot be changed; deactivate equipment and create a replacement.'})
            mapping_tank = None
            mapping_reason = data.pop('mapping_reason', '')
            mapping_expected_revision = data.pop('mapping_expected_revision', None)
            if kind == 'pumps':
                tank_id = data.pop('tank_id', obj.tank_id if obj else None)
                if obj is None and tank_id is None:
                    raise ValidationError({'tank': 'A tank is required for a new pump.'})
                if obj and obj.tank_id and tank_id is None:
                    raise ValidationError({'tank': 'An existing mapping cannot be removed; deactivate the pump instead.'})
                if tank_id is not None:
                    mapping_tank = Tank.objects.filter(pk=tank_id, station=station, active=True, product_type=data.get('product_type', obj.product_type if obj else None)).first()
                    if mapping_tank is None:
                        raise ValidationError({'tank': 'Choose an active tank of the same station and product.'})
                if obj and obj.tank_id != tank_id:
                    protect_results(station, timezone.localdate(timezone=ZoneInfo('Africa/Lagos')))
                    current_mapping = PumpTankMapping.objects.filter(pump=obj, is_current=True).order_by('-effective_from', '-id').first()
                    if current_mapping and mapping_expected_revision != current_mapping.id:
                        raise ValidationError({'mapping_expected_revision': 'Provide the current mapping revision ID; refresh if it has changed.'})
                data['tank'] = mapping_tank
            previous_tank_id = obj.tank_id if kind == 'pumps' and obj else None
            if obj:
                for key, value in data.items():
                    setattr(obj, key, value)
            else:
                obj = model(**data)
            check_model(obj)
            try:
                if kind == 'pumps':
                    obj._mapping_authorized = True
                obj.save()
                if kind == 'pumps' and mapping_tank and previous_tank_id != mapping_tank.id:
                    today = timezone.localdate(timezone=ZoneInfo('Africa/Lagos'))
                    previous = PumpTankMapping.objects.filter(pump=obj, effective_from=today, is_current=True).first()
                    if previous:
                        if not mapping_reason.strip():
                            raise ValidationError({'mapping_reason': 'A same-day mapping correction requires a reason.'})
                        previous.is_current = False
                        previous.save(update_fields=['is_current'])
                    PumpTankMapping.objects.create(pump=obj, tank=mapping_tank, effective_from=today, recorded_by=request.user, reason=mapping_reason, supersedes=previous)
            except IntegrityError:
                raise ValidationError({'detail': 'A conflicting equipment configuration already exists.'})
            from ..services.stages import capture_equipment_snapshot
            capture_equipment_snapshot(station, request.user, equipment_day)
            return Response(serializer_class(obj).data, status=status.HTTP_200_OK if pk else status.HTTP_201_CREATED)


class MappingHistoryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pump_id):
        station = station_for(request.user, request=request)
        if not Pump.objects.filter(pk=pump_id, station=station).exists():
            raise Http404
        rows = PumpTankMapping.objects.filter(pump_id=pump_id).order_by('-effective_from', '-recorded_at', '-id')
        return Response([{'id': row.id, 'pump': row.pump_id, 'tank': row.tank_id, 'effective_from': row.effective_from,
                          'recorded_by': row.recorded_by_id, 'recorded_at': row.recorded_at, 'reason': row.reason,
                          'is_current': row.is_current, 'supersedes': row.supersedes_id} for row in rows])


class OpeningInput(serializers.ModelSerializer):
    trading_date = BusinessDateField()
    class Meta:
        model = VerifiedOpening
        fields = ('id', 'tank', 'nozzle', 'trading_date', 'reading', 'reason', 'meter_replaced', 'verified_by', 'verified_at',
                  'withdrawn_at', 'withdrawn_by', 'withdrawal_reason')
        read_only_fields = ('id', 'verified_by', 'verified_at', 'withdrawn_at', 'withdrawn_by', 'withdrawal_reason')


def refuse_unused_opening(station, data):
    """An opening that would be saved and then ignored must not look as if it worked."""
    from ..models import StageReading, StageRevision, TradingDay
    from ..services.stages import opening_values
    day = data['trading_date']
    current = opening_values(StageReading(revision=StageRevision(day=TradingDay(station=station, trading_date=day)),
                                          nozzle=data.get('nozzle'), tank=data.get('tank')), include_unreviewed=True)
    earlier = current['opening_source'] or current['legacy_tank_reading']
    if current['verified_opening'] and current['verified_opening'].meter_replaced:
        raise ValidationError({'detail': f'A replaced meter already sets the opening for {day}, so this reading would not be used. '
                                         'To change it, send the reading again as a replaced meter with a reason, or withdraw the replacement.'})
    if earlier:
        since = earlier.revision.day.trading_date if current['opening_source'] else earlier.daily_entry.entry_date
        advice = ('If the meter was replaced, record it as a replaced meter; if the closing is wrong, correct that day.' if data.get('nozzle')
                  else 'If that closing is wrong, correct that day.')
        raise ValidationError({'detail': f'The closing reading of {since} already opens {day}, so this reading would not be used. {advice}'})


class OpeningView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        station = station_for(request.user, request=request)
        qs = VerifiedOpening.objects.filter(Q(tank__station=station) | Q(nozzle__pump__station=station)).order_by('-trading_date', '-verified_at', '-id')
        for key in ('tank', 'nozzle'):
            if key in request.query_params:
                try:
                    equipment_id = int(request.query_params[key])
                except ValueError:
                    raise ValidationError({key: 'Use a valid equipment ID.'})
                qs = qs.filter(**{key + '_id': equipment_id})
        if request.query_params.get('date'):
            qs = qs.filter(trading_date__lte=query_date(request.query_params['date']))
        return Response(OpeningInput(qs, many=True).data)

    def post(self, request):
        station = station_for(request.user, request=request, write=True)
        serializer = OpeningInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        tank, nozzle = data.get('tank'), data.get('nozzle')
        if bool(tank) == bool(nozzle) or (tank and tank.station_id != station.id) or (nozzle and nozzle.pump.station_id != station.id):
            raise ValidationError({'detail': 'Choose exactly one equipment item in your station.'})
        if data.get('meter_replaced'):
            if not nozzle:
                raise ValidationError({'meter_replaced': 'Only a pump nozzle has a meter that can be replaced.'})
            if not data.get('reason', '').strip():
                raise ValidationError({'reason': 'Say why the meter was replaced or reset.'})
            from ..services.stage_deadlines import LAGOS
            if data['trading_date'] > timezone.localdate(timezone=LAGOS):
                raise ValidationError({'trading_date': 'A meter replacement cannot be dated in the future.'})
        with transaction.atomic():
            lock_authorized_station(request, station, write=True)
            from ..services.month_closure import require_open
            require_open(station, data['trading_date'], onward=True)
            # As with prices, an owner's reasoned correction is allowed; affected days
            # are recalculated and their earlier results kept.
            if not data.get('reason', '').strip():
                protect_results(station, data['trading_date'])
            previous = VerifiedOpening.objects.filter(tank=tank, nozzle=nozzle, trading_date=data['trading_date']).exists()
            if previous and not data.get('reason', '').strip():
                raise ValidationError({'reason': 'A correction requires a reason.'})
            if not data.get('meter_replaced'):
                refuse_unused_opening(station, data)
            obj = VerifiedOpening(**data, verified_by=request.user)
            check_model(obj)
            obj.save()
            opening_changed(station, obj, f'verified opening {obj.pk}')
        return Response({**OpeningInput(obj).data, 'recalculation': recalculate_from(station, data['trading_date'], request.user)}, status=201)


def opening_changed(station, opening, source):
    """Keep submitted readings and have later days read their openings again."""
    from ..models import StageRevision
    from ..services.physical import invalidate
    invalidate(station, opening.trading_date, f'Invalidated by {source}.')
    StageRevision.objects.filter(day__station=station, day__trading_date__gte=opening.trading_date, stage='operational', status='submitted').update(
        calculation_status='unavailable', calculation_reason=f'Invalidated by {source}; historical review is required.')


class OpeningWithdrawalView(APIView):
    """The owner takes back a meter replacement; the previous closing opens the nozzle again."""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        class Input(serializers.Serializer):
            reason = serializers.CharField()
        station = station_for(request.user, request=request, write=True)
        payload = Input(data=request.data); payload.is_valid(raise_exception=True)
        with transaction.atomic():
            lock_authorized_station(request, station, write=True)
            obj = VerifiedOpening.objects.filter(Q(tank__station=station) | Q(nozzle__pump__station=station), pk=pk).first()
            if not obj: raise Http404
            if not obj.meter_replaced:
                raise ValidationError({'detail': 'Only a meter replacement can be withdrawn.'})
            if not obj.withdrawn_at:
                from ..services.month_closure import require_open
                require_open(station, obj.trading_date, onward=True)
                # Corrected versions go together, or an earlier one would come back into use.
                VerifiedOpening.objects.filter(nozzle=obj.nozzle, trading_date=obj.trading_date, meter_replaced=True, withdrawn_at__isnull=True).update(
                    withdrawn_at=timezone.now(), withdrawn_by=request.user, withdrawal_reason=payload.validated_data['reason'])
                obj.refresh_from_db()
                opening_changed(station, obj, f'withdrawal of meter replacement {obj.pk}')
        return Response({**OpeningInput(obj).data, 'recalculation': recalculate_from(station, obj.trading_date, request.user)})


class PriceInput(serializers.ModelSerializer):
    effective_from = BusinessDateField()
    expected_revision = serializers.IntegerField(write_only=True, required=False, min_value=1)
    class Meta:
        model = ProductPrice
        fields = ('id', 'product_type', 'kind', 'amount', 'effective_from', 'reason', 'is_current', 'supersedes', 'created_by', 'created_at', 'expected_revision')
        read_only_fields = ('id', 'is_current', 'supersedes', 'created_by', 'created_at')


class SettingsInput(serializers.ModelSerializer):
    effective_from = BusinessDateField()
    delivery_tolerance = serializers.SerializerMethodField()
    class Meta:
        model = ProductReconciliationSettings
        fields = ('id', 'product_type', 'effective_from', 'calibration_rate', 'calibration_tolerance', 'physical_tolerance', 'financial_tolerance', 'delivery_tolerance', 'created_by', 'created_at')
        read_only_fields = ('id', 'created_by', 'created_at')
    def get_delivery_tolerance(self, obj):
        return '0'
    def validate(self, attrs):
        if 'delivery_tolerance' in self.initial_data:
            raise serializers.ValidationError({'delivery_tolerance': 'Delivery tolerance is fixed at zero.'})
        return attrs


def refuse_price_after_submission(station, data):
    """Once a day's money record is official, only an owner may change its price.

    A first price is not a change, so a manager is never left waiting for one.
    """
    from ..services.calculations import resolve_price
    from ..services.price_history import first_financial_submission
    day = data['effective_from']
    current = resolve_price(station, data['product_type'], data['kind'], day)['amount']
    if current is not None and current != data['amount'] and first_financial_submission(station, day):
        raise ValidationError({'detail': 'The money record for this day has been sent, so its price can no longer be changed here. '
                                         'If the price is wrong, tell the owner. Only the owner can change it now.'})


class VersionedSettingsView(APIView):
    permission_classes = [IsAuthenticated]
    model = None
    serializer_class = None

    def get(self, request):
        station = station_for(request.user, request=request)
        qs = self.model.objects.filter(station=station)
        if request.query_params.get('product_type'):
            qs = qs.filter(product_type=request.query_params['product_type'])
        if request.query_params.get('date'):
            qs = qs.filter(effective_from__lte=query_date(request.query_params['date']))
        return Response(self.serializer_class(qs.order_by('-effective_from', '-id'), many=True).data)

    def post(self, request):
        station = station_for(request.user, request=request, write=self.model is ProductReconciliationSettings)
        unknown = set(request.data) - set(self.serializer_class().fields)
        if unknown:
            raise ValidationError({'detail': 'Unexpected fields: ' + ', '.join(sorted(unknown))})
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        expected_revision = data.pop('expected_revision', None)
        if self.model is ProductPrice and request.user.role == User.Role.MANAGER:
            if data['kind'] != ProductPrice.Kind.SELLING or data['effective_from'] != timezone.localdate(timezone=ZoneInfo('Africa/Lagos')):
                raise ValidationError({'detail': 'Managers may only set today’s selling price.'})
        with transaction.atomic():
            lock_authorized_station(request, station)
            if self.model is ProductPrice and request.user.role == User.Role.MANAGER:
                refuse_price_after_submission(station, data)
            if self.model is ProductPrice:
                previous = ProductPrice.objects.filter(station=station, product_type=data['product_type'], kind=data['kind'], effective_from=data['effective_from'], is_current=True).first()
                if previous and previous.amount == data['amount']:
                    return Response(self.serializer_class(previous).data, status=200)
            from ..services.month_closure import require_open
            require_open(station, data['effective_from'], onward=True)
            legacy_price_correction = (self.model is ProductPrice and request.user.role == User.Role.OWNER
                                       and bool(data.get('reason', '').strip()))
            if not legacy_price_correction:
                protect_results(station, data['effective_from'], include_physical=self.model is ProductReconciliationSettings)
            if self.model is ProductPrice:
                if previous:
                    if expected_revision != previous.id:
                        raise ValidationError({'expected_revision': 'Provide the current price revision ID; refresh if it has changed.'})
                    if not data.get('reason', '').strip():
                        raise ValidationError({'reason': 'A price correction requires a reason.'})
                    previous.is_current = False
                    previous.save(update_fields=['is_current'])
                    data['supersedes'] = previous
            obj = self.model(**data, station=station, created_by=request.user)
            check_model(obj)
            try:
                obj.save()
                from ..services.financial import invalidate as invalidate_financial
                invalidate_financial(station, data['effective_from'], f'Invalidated by configuration {obj.pk}.')
                if legacy_price_correction:
                    DailyEntry.objects.filter(station=station, status='submitted', entry_date__gte=data['effective_from'], calculation_status='available').update(
                        calculation_status='unavailable', calculation_reason=f'Invalidated by price revision {obj.pk}.')
                if self.model is ProductReconciliationSettings:
                    from ..services.physical import invalidate
                    invalidate(station, data['effective_from'], f'Invalidated by reconciliation settings {obj.pk}.')
            except IntegrityError:
                raise ValidationError({'effective_from': 'A configuration already exists for this date.'})
        return Response({**self.serializer_class(obj).data,
                         'recalculation': recalculate_from(station, data['effective_from'], request.user)}, status=201)


class PriceView(VersionedSettingsView):
    model = ProductPrice
    serializer_class = PriceInput

    def get(self, request):
        if request.query_params.get('resolved') != 'true':
            return super().get(request)
        station = station_for(request.user, request=request)
        product = request.query_params.get('product_type')
        if product not in Pump.ProductType.values or not request.query_params.get('date'):
            raise ValidationError({'detail': 'Provide product_type and date for resolved prices.'})
        day = query_date(request.query_params['date'])
        from ..services.calculations import resolve_price
        def representation(kind):
            value = resolve_price(station, product, kind, day)
            value['amount'] = str(value['amount']) if value['amount'] is not None else None
            value['effective_from'] = ProductPrice.objects.filter(
                pk=value['price_id'], station=station,
            ).values_list('effective_from', flat=True).first() if value['price_id'] else None
            return value
        return Response({'product_type': product, 'date': day,
                         'selling': representation(ProductPrice.Kind.SELLING),
                         'landing': representation(ProductPrice.Kind.LANDING)})


class ProductReconciliationView(VersionedSettingsView):
    model = ProductReconciliationSettings
    serializer_class = SettingsInput
