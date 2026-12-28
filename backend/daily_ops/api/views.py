
import uuid
import logging
import hashlib
import json
from collections import defaultdict
from decimal import Decimal
from datetime import date, timedelta
import calendar

from django.db import IntegrityError, transaction
from django.db.models import Model
from django.db.models import Q
from django.http import FileResponse, Http404
from django.middleware.csrf import get_token
from django.utils import timezone

from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import (
    DailyEntry,
    DailyResult,
    FinancialTransaction,
    ProductSettings,
    ReconciliationSettings,
    Pump,
    PumpReading,
    PumpReadingEvidence,
    Tank,
    TankReading,
    TankReadingEvidence,
    User,
)
from ..services.orchestration import simulate_daily_entry, save_daily_result
from ..services.calculations import MissingOpeningError, resolve_price
from ..services.querysets import official_daily_entry_ids
from ..services.invalidation import invalidate_downstream_results
from .permissions import IsManager
from ..services.access import platform_admin
from .business_dates import inclusive_dates, query_date
from .foundation import lock_authorized_station, protect_results, station_for, viewer_station
from .serializers import (
    DailyEntrySerializer,
    DailyResultSerializer,
    EvidenceUploadSerializer,
    PumpSerializer,
    ProductSettingsSerializer,
    ReconciliationSettingsSerializer,
    TankSerializer,
)

logger = logging.getLogger(__name__)


def submission_fingerprint(validated_data):
    def normalize(value):
        if isinstance(value, Model):
            return value.pk
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [normalize(item) for item in value]
        return str(value) if isinstance(value, Decimal) or hasattr(value, 'isoformat') else value
    encoded = json.dumps(normalize(validated_data), sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


class CsrfTokenView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        token = get_token(request)
        response = Response({"csrfToken": token})
        response["Cache-Control"] = "no-store"
        return response


class CurrentUserView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        station = None
        if user.station_id or request.headers.get('X-Station-ID'):
            try: station = station_for(user, request=request, review=True)
            except Http404:
                if request.headers.get('X-Station-ID'): raise

        has_platform_access = platform_admin(user)
        return Response({
            "id": user.id,
            "username": user.username,
            "role": user.role,
            "station": station.name if station else None,
            "station_id": station.id if station else None,
            "organization_id": station.organization_id if station else None,
            "platform_capabilities": {
                "access_administration": has_platform_access,
                "security_audit": has_platform_access,
                "security_monitoring": has_platform_access,
            },
        })


class AuthorizedStationsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from ..models import Station
        user = request.user
        if not user.is_active or user.role not in (User.Role.OWNER, User.Role.MANAGER, User.Role.SUPERVISOR):
            raise Http404
        assigned = Station.objects.filter(organization__active=True,
            organization__memberships__user=user, organization__memberships__active=True,
            organization__memberships__role=user.role, assignments__user=user,
            assignments__active=True, assignments__role=user.role).distinct()
        rows = list(assigned.order_by('id').values('id','name','organization_id','operational_cutover'))
        if user.station_id and user.station.organization_id is None:
            rows.append({'id':user.station_id,'name':user.station.name,'organization_id':None,'operational_cutover':user.station.operational_cutover})
        return Response({'stations':rows})


class StationEquipmentView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not station_for(request.user, request=request).id:
            return Response(
                {"detail": "Your account is not assigned to a station."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        station = station_for(request.user, request=request)

        pumps = Pump.objects.filter(station=station, active=True)
        tanks = Tank.objects.filter(station=station, active=True)

        return Response({
            "pumps": PumpSerializer(pumps, many=True).data,
            "tanks": TankSerializer(tanks, many=True).data,
        })


class StationProductSettingsView(APIView):
    """Read station product settings; owners may add effective-dated versions."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not station_for(request.user, request=request).id or request.user.role not in {
            User.Role.MANAGER, User.Role.OWNER
        }:
            raise Http404("Settings not found.")
        settings_rows = ProductSettings.objects.filter(
            station=station_for(request.user, request=request)
        ).order_by("-effective_from", "product_type")
        if request.query_params.get('history') == 'raw':
            return Response(ProductSettingsSerializer(settings_rows, many=True).data)
        from ..models import ProductPrice
        legacy = {(r.product_type, r.effective_from): r for r in settings_rows}
        price_dates = ProductPrice.objects.filter(station=station_for(request.user, request=request), is_current=True).values_list('product_type', 'effective_from')
        keys = set(legacy) | set(price_dates)
        rows = []
        for product, day in sorted(keys, key=lambda item: (item[1], item[0]), reverse=True):
            selling = resolve_price(station_for(request.user, request=request), product, ProductPrice.Kind.SELLING, day)
            landing = resolve_price(station_for(request.user, request=request), product, ProductPrice.Kind.LANDING, day)
            row = legacy.get((product, day))
            rows.append({'id': row.id if row else None, 'product_type': product, 'effective_from': day.isoformat(),
                         'selling_price': str(selling['amount']) if selling['amount'] is not None else None,
                         'landing_cost': str(landing['amount']) if landing['amount'] is not None else None,
                         'invalid_legacy': selling['invalid_legacy'] or landing['invalid_legacy']})
        return Response(rows)

    def post(self, request):
        if not station_for(request.user, request=request).id or request.user.role != User.Role.OWNER:
            raise Http404("Settings not found.")
        serializer = ProductSettingsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        duplicate = ProductSettings.objects.filter(
            station=station_for(request.user, request=request),
            product_type=serializer.validated_data["product_type"],
            effective_from=serializer.validated_data["effective_from"],
        ).exists()
        if duplicate:
            raise ValidationError({
                "effective_from": "Settings already exist for this product and effective date."
            })
        try:
            with transaction.atomic():
                from ..models import ProductPrice
                lock_authorized_station(request, station_for(request.user, request=request), write=True)
                from ..services.month_closure import require_open
                require_open(station_for(request.user, request=request), serializer.validated_data['effective_from'], onward=True)
                protect_results(station_for(request.user, request=request), serializer.validated_data['effective_from'], include_physical=False)
                instance = serializer.save(station=station_for(request.user, request=request))
                from ..services.financial import invalidate as invalidate_financial
                invalidate_financial(instance.station, instance.effective_from, f'Invalidated by legacy price settings {instance.pk}.')
                for kind, amount in [('selling', instance.selling_price), ('landing', instance.landing_cost)]:
                    ProductPrice.objects.create(station=instance.station, product_type=instance.product_type, kind=kind, amount=amount, effective_from=instance.effective_from, created_by=request.user)
        except IntegrityError:
            raise ValidationError({'effective_from': 'A price already exists for this product and effective date.'})
        from .foundation import recalculate_from
        recalculation = recalculate_from(instance.station, instance.effective_from, request.user)
        return Response({**ProductSettingsSerializer(instance).data, 'recalculation': recalculation}, status=status.HTTP_201_CREATED)


class StationReconciliationSettingsView(APIView):
    """Read station reconciliation settings; owners may add new versions."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not station_for(request.user, request=request).id or request.user.role not in {
            User.Role.MANAGER, User.Role.OWNER
        }:
            raise Http404("Settings not found.")
        settings_rows = ReconciliationSettings.objects.filter(
            station=station_for(request.user, request=request)
        ).order_by("-effective_from")
        return Response(ReconciliationSettingsSerializer(settings_rows, many=True).data)

    def post(self, request):
        if not station_for(request.user, request=request).id or request.user.role != User.Role.OWNER:
            raise Http404("Settings not found.")
        serializer = ReconciliationSettingsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        duplicate = ReconciliationSettings.objects.filter(
            station=station_for(request.user, request=request),
            effective_from=serializer.validated_data["effective_from"],
        ).exists()
        if duplicate:
            raise ValidationError({
                "effective_from": "Reconciliation settings already exist for this effective date."
            })
        try:
            with transaction.atomic():
                lock_authorized_station(request, station_for(request.user, request=request), write=True)
                from ..services.month_closure import require_open
                require_open(station_for(request.user, request=request), serializer.validated_data['effective_from'], onward=True)
                protect_results(station_for(request.user, request=request), serializer.validated_data['effective_from'])
                instance = serializer.save(station=station_for(request.user, request=request))
        except IntegrityError:
            raise ValidationError({'effective_from': 'Reconciliation settings already exist for this effective date.'})
        return Response(ReconciliationSettingsSerializer(instance).data, status=status.HTTP_201_CREATED)


class DailyEntryCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        """List the authenticated manager's resumable drafts."""
        if not station_for(request.user, request=request).id or request.user.role not in (User.Role.OWNER, User.Role.MANAGER):
            raise Http404
        drafts = DailyEntry.objects.filter(station=station_for(request.user, request=request))
        if request.user.role == User.Role.MANAGER:
            drafts = drafts.filter(manager=request.user, status=DailyEntry.Status.DRAFT)
        drafts = drafts.order_by('-created_at')
        return Response([self.draft_summary(entry) for entry in drafts])

    @staticmethod
    def draft_summary(entry):
        return {
            "id": entry.id,
            "entry_date": entry.entry_date,
            "status": entry.status,
            "calculation_status": entry.calculation_status,
            "calculation_reason": entry.calculation_reason,
            "manager": entry.manager_id,
            "created_at": entry.created_at,
            "submitted_at": entry.submitted_at,
            "notes": entry.notes,
            "pump_count": entry.pump_readings.count(),
            "tank_count": entry.tank_readings.count(),
            "financial_transaction_count": entry.financial_transactions.count(),
        }

    def post(self, request):
        return Response({'detail': 'Legacy daily submission writes are disabled. Use /api/trading-days/{date}/{stage}/draft/ and the two-stage submission endpoints.'}, status=status.HTTP_410_GONE)

    @staticmethod
    def entry_response(entry, replayed=False):
        return Response({
            "id": entry.id,
            "entry_date": entry.entry_date,
            "status": entry.status,
            "notes": entry.notes,
            "pump_reading_ids": list(
                entry.pump_readings.order_by("id").values_list(
                    "id", flat=True
                )
            ),
            "tank_reading_ids": list(
                entry.tank_readings.order_by("id").values_list(
                    "id", flat=True
                )
            ),
            "replayed": replayed,
        }, status=status.HTTP_200_OK)


def schedule_evidence_file_deletion(evidence_rows):
    """Delete stored image files after the surrounding DB transaction commits."""
    for evidence in evidence_rows:
        image = getattr(evidence, "image", None)
        if image and image.name:
            storage = image.storage
            name = image.name
            transaction.on_commit(lambda storage=storage, name=name: storage.delete(name))


class DailyEntryDetailView(APIView):
    """Retrieve, update, or explicitly discard a manager-owned draft."""
    permission_classes = [IsAuthenticated]

    def get_entry(self, request, entry_id):
        if not station_for(request.user, request=request).id or request.user.role not in (User.Role.OWNER, User.Role.MANAGER):
            raise Http404
        entries = DailyEntry.objects.filter(id=entry_id, station=station_for(request.user, request=request))
        if request.user.role == User.Role.MANAGER:
            entries = entries.filter(manager=request.user)
        entry = entries.first()
        if entry is None:
            raise Http404("Daily entry not found.")
        return entry

    def get(self, request, entry_id):
        entry = self.get_entry(request, entry_id)
        detail = self.entry_detail(entry)
        if request.user.role == User.Role.MANAGER:
            # The old combined result holds expected sales, which a manager must not see.
            detail['calculation_record'] = None
        return Response(detail)

    @staticmethod
    def entry_detail(entry):
        stored_result = None
        if hasattr(entry, 'result'):
            official = DailyEntry.objects.filter(pk=entry.pk, pk__in=official_daily_entry_ids(entry.station)).exists()
            stored_result = {
                'is_current': official and entry.calculation_status == DailyEntry.CalculationStatus.AVAILABLE,
                'calculation_status': entry.calculation_status,
                'calculation_reason': entry.calculation_reason,
                'values': DailyResultSerializer(entry.result).data,
            }
        return {
            "id": entry.id,
            "entry_date": entry.entry_date,
            "status": entry.status,
            "calculation_status": entry.calculation_status,
            "calculation_reason": entry.calculation_reason,
            "manager": entry.manager_id,
            "created_at": entry.created_at,
            "submitted_at": entry.submitted_at,
            "calculation_record": stored_result,
            "notes": entry.notes,
            "pump_readings": [
                {
                    "id": reading.id,
                    "pump": reading.pump_id,
                    "label": reading.pump.label,
                    "product_type": reading.pump.product_type,
                    "closing_reading": str(reading.closing_reading),
                    "evidence_count": reading.evidence_photos.count(),
                    "evidence": [{'id': photo.id, 'image_url': f'/api/evidence/pump/{photo.id}/image/', 'uploaded_by': photo.uploaded_by_id, 'uploaded_at': photo.uploaded_at} for photo in reading.evidence_photos.all()],
                }
                for reading in entry.pump_readings.select_related("pump").order_by("id")
            ],
            "tank_readings": [
                {
                    "id": reading.id,
                    "tank": reading.tank_id,
                    "label": reading.tank.label,
                    "product_type": reading.tank.product_type,
                    "closing_reading": str(reading.closing_reading),
                    "evidence_count": reading.evidence_photos.count(),
                    "evidence": [{'id': photo.id, 'image_url': f'/api/evidence/tank/{photo.id}/image/', 'uploaded_by': photo.uploaded_by_id, 'uploaded_at': photo.uploaded_at} for photo in reading.evidence_photos.all()],
                }
                for reading in entry.tank_readings.select_related("tank").order_by("id")
            ],
            "financial_transactions": [
                {
                    "id": item.id,
                    "product_type": item.product_type,
                    "transaction_type": item.transaction_type,
                    "amount": str(item.amount),
                    "description": item.description,
                }
                for item in entry.financial_transactions.order_by("id")
            ],
        }

    def patch(self, request, entry_id):
        return Response({'detail': 'Legacy daily submission writes are disabled. Use /api/trading-days/{date}/{stage}/draft/ and the two-stage submission endpoints.'}, status=status.HTTP_410_GONE)

    def delete(self, request, entry_id):
        return Response({'detail': 'Legacy daily submission writes are disabled. Use /api/trading-days/{date}/{stage}/draft/ and the two-stage submission endpoints.'}, status=status.HTTP_410_GONE)


class EvidenceUploadBaseView(APIView):
    permission_classes = [IsManager]
    parser_classes = [MultiPartParser, FormParser]

    evidence_model = None
    reading_model = None
    reading_relation = None
    input_serializer_class = None

    def post(self, request, reading_id):
        return Response({'detail': 'Legacy daily submission writes are disabled. Use /api/trading-days/{date}/{stage}/draft/ and the two-stage submission endpoints.'}, status=status.HTTP_410_GONE)


class PumpEvidenceUploadView(EvidenceUploadBaseView):
    evidence_model = PumpReadingEvidence
    reading_model = PumpReading
    reading_relation = "pump_reading"
    input_serializer_class = EvidenceUploadSerializer


class TankEvidenceUploadView(EvidenceUploadBaseView):
    evidence_model = TankReadingEvidence
    reading_model = TankReading
    reading_relation = "tank_reading"
    input_serializer_class = EvidenceUploadSerializer

def calculate_submitted_entry(entry):
    try:
        with transaction.atomic():
            from ..models import StageRevision
            if StageRevision.objects.filter(day__station=entry.station, day__trading_date__lte=entry.entry_date, status='submitted').exists():
                raise ValueError('Legacy calculation cannot cross into two-stage trading history; historical reconciliation is unavailable.')
            if DailyResult.objects.filter(daily_entry=entry).exists():
                raise ValueError('An existing result requires historical review before recalculation.')
            simulation = simulate_daily_entry(entry)
            save_daily_result(entry, simulation)
        entry.calculation_status = DailyEntry.CalculationStatus.AVAILABLE
        entry.calculation_reason = ''
    except Exception as exc:
        logger.exception('Calculation unavailable for submitted entry %s', entry.id)
        entry.calculation_status = DailyEntry.CalculationStatus.UNAVAILABLE
        entry.calculation_reason = str(exc) if isinstance(exc, ValueError) else 'Calculation could not be completed. Retry or investigate.'
    entry.save(update_fields=['calculation_status', 'calculation_reason'])


class FinaliseDailyEntryView(APIView):
    permission_classes = [IsManager]

    def post(self, request, entry_id):
        return Response({'detail': 'Legacy daily submission writes are disabled. Use /api/trading-days/{date}/{stage}/draft/ and the two-stage submission endpoints.'}, status=status.HTTP_410_GONE)


class RetryCalculationView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, entry_id):
        return Response({'detail': 'Legacy daily submission writes are disabled. Use /api/trading-days/{date}/{stage}/draft/ and the two-stage submission endpoints.'}, status=status.HTTP_410_GONE)



class EvidenceImageView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, evidence_type, evidence_id):
        if not station_for(request.user, request=request).id:
            raise Http404("Evidence not found.")

        if evidence_type == "pump":
            evidence = PumpReadingEvidence.objects.select_related(
                "pump_reading__daily_entry"
            ).filter(
                id=evidence_id,
                pump_reading__daily_entry__station=station_for(request.user, request=request),
            ).first()

            entry = evidence.pump_reading.daily_entry if evidence else None

        elif evidence_type == "tank":
            evidence = TankReadingEvidence.objects.select_related(
                "tank_reading__daily_entry"
            ).filter(
                id=evidence_id,
                tank_reading__daily_entry__station=station_for(request.user, request=request),
            ).first()

            entry = evidence.tank_reading.daily_entry if evidence else None

        else:
            raise Http404("Evidence not found.")

        if evidence is None or entry is None:
            raise Http404("Evidence not found.")

        if request.user.role == User.Role.MANAGER:
            if entry.manager_id != request.user.id:
                raise Http404("Evidence not found.")
        elif request.user.role == User.Role.OWNER:
            pass
        else:
            raise Http404("Evidence not found.")

        response = FileResponse(evidence.image.open("rb"))
        response["Cache-Control"] = "private, no-store"
        return response


def parse_report_date(value, field_name):
    return query_date(value, field_name)


def report_date_bounds(query_params):
    selected_date_value = query_params.get("date")
    start_value = query_params.get("start_date")
    end_value = query_params.get("end_date")

    if selected_date_value and (start_value or end_value):
        raise ValidationError({
            "date": "Use either date or a date range, not both."
        })

    if selected_date_value:
        selected_date = parse_report_date(
            selected_date_value, "date"
        )
        return selected_date, selected_date

    start_date = (
        parse_report_date(start_value, "start_date")
        if start_value else None
    )
    end_date = (
        parse_report_date(end_value, "end_date")
        if end_value else None
    )

    if start_date and end_date and start_date > end_date:
        raise ValidationError({
            "start_date": "Start date cannot be after end date."
        })

    return start_date, end_date


def apply_report_date_filters(queryset, query_params, date_field='daily_entry__entry_date'):
    start_date, end_date = report_date_bounds(query_params)
    if start_date:
        queryset = queryset.filter(**{date_field + '__gte': start_date})
    if end_date:
        queryset = queryset.filter(**{date_field + '__lte': end_date})
    return queryset


REPORT_METRICS = (
    "pump_volume",
    "tank_movement",
    "physical_difference",
    "expected_revenue",
    "actual_sales",
    "financial_difference",
    "fuel_cost",
    "gross_profit",
    "expenses",
    "net_profit",
)


def report_completeness(entries, start_date, end_date):
    """Describe official facts, including cases excluded from totals.

    Missing dates are calendar dates with no submission, not a claim that the
    station was scheduled to trade; no trading calendar has been confirmed.
    """
    entries = list(entries)
    missing_calculations = []
    for entry in entries:
        has_result = hasattr(entry, 'result')
        if entry.calculation_status != DailyEntry.CalculationStatus.AVAILABLE or not has_result:
            missing_calculations.append({
                'entry_id': entry.id,
                'date': entry.entry_date.isoformat(),
                'status': entry.calculation_status if entry.calculation_status != DailyEntry.CalculationStatus.AVAILABLE else 'unavailable',
                'reason': entry.calculation_reason or ('Calculation pending.' if entry.calculation_status == DailyEntry.CalculationStatus.PENDING else 'No saved calculation is available.'),
                **({'stage_revisions': entry.stage_revisions} if hasattr(entry, 'stage_revisions') else {}),
            })
    missing_count, missing_dates, truncated = None, None, False
    if start_date is not None and end_date is not None:
        submitted_dates = {entry.entry_date for entry in entries}
        missing_count = (end_date - start_date).days + 1 - len(submitted_dates)
        missing_dates = []
        for day in inclusive_dates(start_date, end_date):
            if len(missing_dates) >= min(missing_count, 366):
                break
            if day not in submitted_dates:
                missing_dates.append(day.isoformat())
        truncated = missing_count > len(missing_dates)
    complete = False if missing_calculations or missing_count else (True if missing_count == 0 else None)
    return {
        'submitted_trading_days': len(entries),
        'available_calculation_days': len(entries) - len(missing_calculations),
        'unavailable_calculation_days': len(missing_calculations),
        'unavailable_calculations': missing_calculations,
        'calendar_dates_without_submissions_count': missing_count,
        'calendar_dates_without_submissions': missing_dates,
        'missing_dates_truncated': truncated,
        'missing_submission_scope': 'calendar_dates_not_confirmed_trading_days' if missing_count is not None else 'unknown_unbounded_range',
        'totals_complete': complete,
    }


def period_for(day, group_by):
    if group_by == 'day':
        return day.isoformat()
    if group_by == 'month':
        return day.strftime('%Y-%m')
    return str(day.year)


def aggregate_daily_results(results, group_by, entries, start_date, end_date):
    """
    Sum saved DailyResult values by day, month or year.

    The queryset must already be filtered to official results from
    the authenticated user's station and the requested date range.
    """
    grouped = defaultdict(
        lambda: {
            "entry_count": 0,
            **{
                metric: Decimal("0.00")
                for metric in REPORT_METRICS
            },
        }
    )

    for result in results:
        entry_date = result.daily_entry.entry_date

        period = period_for(entry_date, group_by)

        summary = grouped[period]
        summary["entry_count"] += 1

        for metric in REPORT_METRICS:
            summary[metric] += (
                getattr(result, metric) or Decimal("0.00")
            )

    entries_by_period = defaultdict(list)
    for entry in entries:
        period = period_for(entry.entry_date, group_by)
        entries_by_period[period].append(entry)
        grouped[period]  # Include periods with unavailable calculations only.
    response = []
    for period, values in sorted(grouped.items(), reverse=True):
        lower, upper = None, None
        if start_date is not None and end_date is not None:
            if group_by == 'day':
                lower = upper = date.fromisoformat(period)
            elif group_by == 'month':
                year, month = map(int, period.split('-'))
                lower, upper = date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
            else:
                lower, upper = date(int(period), 1, 1), date(int(period), 12, 31)
            lower, upper = max(lower, start_date), min(upper, end_date)
        response.append({
            'period': period,
            'entry_count': values['entry_count'],
            **{metric: f"{values[metric]:.2f}" if values['entry_count'] else None for metric in REPORT_METRICS},
            'completeness': report_completeness(entries_by_period[period], lower, upper),
        })
    return response


class DailyResultListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        group_by = request.query_params.get("group_by")

        if group_by and group_by not in {"day", "month", "year"}:
            raise ValidationError({
                "group_by": "Choose day, month or year."
            })

        start_date, end_date = report_date_bounds(request.query_params)
        if not viewer_station(request).id:
            return Response({'group_by': group_by, 'results': [], 'completeness': None})
        entries = official_report_entries(viewer_station(request), request.query_params)
        results = [entry.result for entry in entries if entry.calculation_status == DailyEntry.CalculationStatus.AVAILABLE and hasattr(entry, 'result')]
        completeness = report_completeness(entries, start_date, end_date)

        if group_by:
            return Response({
                "group_by": group_by,
                "results": aggregate_daily_results(results, group_by, entries, start_date, end_date),
                "completeness": completeness,
            })

        return Response({'results': DailyResultSerializer(results, many=True).data, 'completeness': completeness})


def official_report_entries(station, query_params):
    # One joined query gives entry status, official selection and result from
    # the same database snapshot, including concurrent invalidations.
    entries = DailyEntry.objects.filter(pk__in=official_daily_entry_ids(station), station=station).select_related('result')
    entries = apply_report_date_filters(entries, query_params, date_field='entry_date')
    legacy = list(entries.order_by('-entry_date', '-created_at', '-id'))
    from types import SimpleNamespace
    from ..services.stages import official_revisions
    stages = official_revisions(station, include_unreviewed=True).select_related('day')
    stages = apply_report_date_filters(stages, query_params, date_field='day__trading_date')
    stage_by_date = {}
    for stage in stages:
        stage_by_date.setdefault(stage.day.trading_date, []).append(stage)
    # Any stage replaces the legacy result for its date: its facts cannot be
    # mixed with the old combined calculation as though it were current.
    legacy_dates = {entry.entry_date for entry in legacy}
    legacy = [entry for entry in legacy if entry.entry_date not in stage_by_date]
    for day, revisions in stage_by_date.items():
        reasons = '; '.join(f'{r.stage}: {r.calculation_reason}' + ('; historical equipment review required' if r.needs_equipment_review else '') + ('; legacy lineage unresolved' if r.needs_legacy_review or (day in legacy_dates and not r.legacy_entry_id) else '') for r in revisions)
        legacy.append(SimpleNamespace(id=None, entry_date=day, calculation_status='unavailable', calculation_reason=reasons, stage_revisions={r.stage: r.pk for r in revisions}))
    return sorted(legacy, key=lambda item: item.entry_date, reverse=True)


class DiscrepancyReportView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        start_date, end_date = report_date_bounds(request.query_params)
        if not viewer_station(request).id:
            return Response({'results': [], 'completeness': None})
        entries = official_report_entries(viewer_station(request), request.query_params)
        results = [entry.result for entry in entries if entry.calculation_status == DailyEntry.CalculationStatus.AVAILABLE and hasattr(entry, 'result') and (entry.result.physical_difference != 0 or entry.result.financial_difference != 0)]
        return Response({'results': DailyResultSerializer(results, many=True).data,
                         'completeness': report_completeness(entries, start_date, end_date)})
