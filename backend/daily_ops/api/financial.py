from django.db import transaction
from django.http import Http404
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..models import FinancialCalculation, FinancialFieldVersion, FinancialCorrectionReview, User
from ..services.financial import calculate_day
from ..services.financial_fields import applicable_fields, publish_field_version
from ..services.month_closure import require_open
from .business_dates import BusinessDateField
from ..services.financial_review import review_detail
from .foundation import lock_authorized_station, station_for, query_date, viewer_station
from .stages import FinancialInput


def pending_reviews(station, day):
    rows = FinancialCorrectionReview.objects.filter(revision__day__station=station, revision__day__trading_date=day).select_related('revision__day').order_by('submitted_at', 'id')
    details = [review_detail(row) for row in rows]
    return [item for item in details if item['review_required'] or item['lineage_resolution_required']]


def detail(row):
    review = FinancialCorrectionReview.objects.filter(revision_id=row.financial_revision_id).select_related('revision__day').first() if row.financial_revision_id else None
    return {'id':row.id, 'trading_date':row.trading_date, 'operational_revision':row.operational_revision_id,
            'financial_revision':row.financial_revision_id, 'physical_calculation':row.physical_calculation_id,
            'current':row.current, 'calculated_by':row.calculated_by_id, 'calculated_at':row.calculated_at,
            'invalidated_at':row.invalidated_at, 'invalidation_reason':row.invalidation_reason,
            'revenue_review':review_detail(review) if review else None,
            'pending_revenue_reviews':pending_reviews(row.station, row.trading_date), **row.payload}


class FinancialCorrectionReviewView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, review_id=None):
        station = station_for(request.user, request=request, write=True)
        rows = FinancialCorrectionReview.objects.filter(revision__day__station=station).select_related('revision__day').order_by('-submitted_at', '-id')
        if review_id is not None:
            row = rows.filter(pk=review_id).first()
            if not row: raise Http404
            return Response(review_detail(row))
        if request.query_params.get('pending') == 'true':
            details = [review_detail(row) for row in rows]
            return Response([item for item in details if item['review_required'] or item['lineage_resolution_required']])
        return Response([review_detail(row) for row in rows])

    def post(self, request, review_id=None):
        from django.utils import timezone
        station = station_for(request.user, request=request, write=True)
        if review_id is None:
            raise serializers.ValidationError({'detail': 'Specify a review ID.'})
        class Input(serializers.Serializer):
            note = serializers.CharField(allow_blank=False, trim_whitespace=True)
        data = Input(data=request.data); data.is_valid(raise_exception=True)
        with transaction.atomic():
            lock_authorized_station(request, station)
            row = FinancialCorrectionReview.objects.select_related('revision__day').filter(pk=review_id, revision__day__station=station).first()
            if not row: raise Http404
            if row.reviewed_at:
                if row.reviewed_by_id != request.user.id or row.review_note != data.validated_data['note']:
                    raise serializers.ValidationError({'detail': 'Review is already recorded and cannot be changed.'})
                return Response(review_detail(row))
            row.reviewed_by = request.user
            row.reviewed_at = timezone.now()
            row.review_note = data.validated_data['note']
            row.save(update_fields=['reviewed_by', 'reviewed_at', 'review_note'])
        return Response(review_detail(row))


class FinancialView(APIView):
    permission_classes = [IsAuthenticated]
    def get(self, request, trading_date):
        station, day = viewer_station(request), query_date(trading_date)
        rows = FinancialCalculation.objects.filter(station=station, trading_date=day).order_by('-id')
        if request.query_params.get('history') == 'true': return Response([detail(r) for r in rows])
        row = rows.filter(current=True).first()
        return Response(detail(row) if row else {'trading_date':day,'status':'unavailable','reason':'Financial calculation has not been run or was invalidated.', 'pending_revenue_reviews':pending_reviews(station, day)})
    def post(self, request, trading_date):
        station, day = station_for(request.user, request=request), query_date(trading_date)
        try: row, created = calculate_day(station, day, request.user)
        except ValueError as exc: raise serializers.ValidationError({'detail':str(exc)})
        if request.user.role == User.Role.MANAGER:
            # The result holds expected sales, which a manager must not see.
            return Response({'id': row.id, 'trading_date': row.trading_date, 'status': row.status}, status=201 if created else 200)
        return Response(detail(row), status=201 if created else 200)


class FieldInput(serializers.Serializer):
    effective_from = BusinessDateField()
    name = serializers.CharField(max_length=120)
    classification = serializers.ChoiceField(choices=FinancialInput().fields['classification'].choices, required=True)
    active = serializers.BooleanField(default=True)
    expected_revision = serializers.IntegerField(required=False, min_value=1)
    reason = serializers.CharField(required=False, allow_blank=True)


def field_detail(obj):
    return {'id':obj.id,'key':str(obj.key),'name':obj.name,'classification':obj.classification,'active':obj.active,'effective_from':obj.effective_from,'current':obj.current,'supersedes':obj.supersedes_id,'reason':obj.reason,'created_by':obj.created_by_id,'created_at':obj.created_at}


class FinancialFieldView(APIView):
    permission_classes = [IsAuthenticated]
    def get(self, request, key=None):
        station = station_for(request.user, request=request)
        rows = FinancialFieldVersion.objects.filter(station=station)
        trading_date = request.query_params.get('trading_date')
        if trading_date is not None:
            rows = applicable_fields(station, query_date(trading_date, 'trading_date'))
        elif not key and request.query_params.get('history') != 'true':
            rows = rows.filter(current=True)
        if key:
            rows = rows.filter(key=key)
        return Response([field_detail(r) for r in rows.order_by('-id')])
    def post(self, request, key=None):
        station = station_for(request.user, request=request, write=True)
        inp = FieldInput(data=request.data); inp.is_valid(raise_exception=True); values = inp.validated_data
        with transaction.atomic():
            lock_authorized_station(request, station, write=True)
            require_open(station, values['effective_from'], onward=True)
            previous = FinancialFieldVersion.objects.filter(station=station,key=key,current=True).first() if key else None
            if key and not previous: raise Http404
            if previous:
                if values.get('expected_revision') != previous.id or not values.get('reason','').strip():
                    raise serializers.ValidationError({'detail':'A current expected_revision and reason are required.'})
            elif values.get('expected_revision'):
                raise serializers.ValidationError({'expected_revision': 'No current revision exists.'})
            obj = publish_field_version(
                station, request.user, previous=previous, effective_from=values['effective_from'],
                name=values['name'], classification=values['classification'], active=values['active'],
                reason=values.get('reason', ''),
            )
        return Response(field_detail(obj),status=201)
