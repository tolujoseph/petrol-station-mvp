"""Two-stage daily collection API. All mutating operations take a station lock."""
import hashlib
import logging
import uuid
from datetime import timedelta
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import F, Q
from django.http import FileResponse, Http404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..models import (DailyEntry, DraftHandover, EquipmentSnapshot, EvidenceRecovery, FinancialLineageRecovery, HistoricalEquipmentResolution, Nozzle, PumpTankMapping, StageDelivery, StageEvidence,
                      StageFinancialFact, StageMovement, StageReading, StageRevision, Tank, TradingDay, User)
from ..services.stage_deadlines import is_late, submission_deadline
from ..services.access import can_access_station, can_publish_corrections
from ..services.financial_fields import applicable_fields
from ..services.month_closure import ClosedAccountingMonth
from ..services.submission_answers import reject_backwards_meters, reject_contradictions, require_answers, validate_confirmed_none
from ..services.stages import official_revisions, opening_for, in_publication_order, invalidate_after_revision, capture_equipment_snapshot
from ..stage_models import PROCESSING_FAILED, RESULTS_KEPT_SEPARATELY
from .business_dates import BusinessDateField
from .foundation import lock_authorized_station, query_date, station_for

logger = logging.getLogger(__name__)


def process_submitted_stage(revision, actor, *, publishing=False):
    """Calculate the day, then later days that depended on it. Facts are already saved."""
    from ..services.processing import process_from
    return process_from(revision.day.station, revision.day.trading_date, actor, publishing=publishing)


class ReadingInput(serializers.Serializer):
    nozzle = serializers.IntegerField(required=False, min_value=1)
    tank = serializers.IntegerField(required=False, min_value=1)
    closing = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0)
    lower_confirmed = serializers.BooleanField(required=False)

    def validate(self, attrs):
        if ('nozzle' in attrs) == ('tank' in attrs):
            raise serializers.ValidationError('Supply exactly one nozzle or tank.')
        return attrs


class DeliveryInput(serializers.Serializer):
    id = serializers.IntegerField(required=False, min_value=1)
    tank = serializers.IntegerField(min_value=1)
    delivery_date = BusinessDateField()
    purchased = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0)
    received = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0)
    supplier = serializers.CharField(required=False, allow_blank=True, max_length=255)
    reference = serializers.CharField(required=False, allow_blank=True, max_length=255)


class MovementInput(serializers.Serializer):
    tank = serializers.IntegerField(min_value=1)
    kind = serializers.ChoiceField(choices=['return', 'calibration', 'vehicle', 'generator', 'other'])
    quantity = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0)
    through_nozzle = serializers.BooleanField()
    description = serializers.CharField(required=False, allow_blank=True)


class FinancialInput(serializers.Serializer):
    id = serializers.IntegerField(required=False, min_value=1)
    field_version = serializers.IntegerField(required=False, min_value=1)
    source_fact = serializers.IntegerField(required=False, min_value=1)
    classification = serializers.ChoiceField(required=False, choices=['gross_cash_sales', 'actual_remaining_cash', 'pos_sales', 'sales_transfer', 'credit_sales', 'expense', 'internal_transfer', 'deposit', 'repayment', 'imprest', 'owner_drawing', 'other'])
    amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0)
    product_type = serializers.ChoiceField(choices=['PMS', 'AGO', ''], required=False, allow_blank=True)
    product_unknown = serializers.BooleanField(required=False)
    fact_date = BusinessDateField(required=False, allow_null=True)
    description = serializers.CharField(required=False, allow_blank=True)
    reference = serializers.CharField(required=False, allow_blank=True, max_length=255)
    recipient = serializers.CharField(required=False, allow_blank=True, max_length=255)
    payment_method = serializers.CharField(required=False, allow_blank=True, max_length=40)

    def to_internal_value(self, data):
        if hasattr(data, 'keys'):
            unknown = set(data.keys()) - set(self.fields)
            if unknown:
                raise serializers.ValidationError({'detail': 'Unexpected fields: ' + ', '.join(sorted(unknown))})
        return super().to_internal_value(data)

    def validate(self, attrs):
        if attrs.get('product_unknown') and attrs.get('product_type'):
            raise serializers.ValidationError({'product_unknown': 'Choose a fuel or Not sure, not both.'})
        # A new explicit answer replaces the opposite one already on the draft.
        if attrs.get('product_unknown'):
            attrs['product_type'] = ''
        elif attrs.get('product_type'):
            attrs['product_unknown'] = False
        return attrs


class DraftInput(serializers.Serializer):
    expected_version = serializers.IntegerField(min_value=1)
    notes = serializers.CharField(required=False, allow_blank=True)
    readings = ReadingInput(many=True, required=False)
    deliveries = DeliveryInput(many=True, required=False)
    movements = MovementInput(many=True, required=False)
    financial_facts = FinancialInput(many=True, required=False)
    confirmed_none = serializers.ListField(child=serializers.CharField(max_length=40), required=False)

    def validate_financial_facts(self, facts):
        ids = [row['id'] for row in facts if 'id' in row]
        sources = [row['source_fact'] for row in facts if 'source_fact' in row]
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError('Duplicate financial fact IDs are not allowed.')
        if len(sources) != len(set(sources)):
            raise serializers.ValidationError('A historical source can appear only once.')
        return facts


def current(day, stage):
    return in_publication_order(day.revisions.filter(stage=stage, status='submitted')).first()


def authorized_revision(request, pk, *, station=None):
    station = station or station_for(request.user, request=request)
    row = StageRevision.objects.select_related('day').filter(pk=pk, day__station=station).first()
    if not row:
        raise Http404
    return row


def inherited_financial_evidence(fact):
    """Evidence stays on its original immutable fact; follow correction lineage."""
    ids, seen = [], set()
    current = fact
    while current.source_fact_id and not current.source_link_untrusted:
        source = current.source_fact
        if source.pk in seen:
            raise ValidationError({'financial_facts': 'Cyclic fact lineage requires review.'})
        seen.add(source.pk)
        ids.extend(source.evidence.values_list('id', flat=True))
        current = source
    return list(dict.fromkeys(ids))


def current_reading_photo(reading):
    return reading.evidence.filter(revision_id=reading.revision_id,
                                   reading_revision=reading.closing_revision, reading_closing=reading.closing).order_by('-id').first()


def detail(rev):
    from ..models import FinancialCorrectionReview
    from ..services.financial_review import review_detail
    revenue_review = FinancialCorrectionReview.objects.filter(revision=rev).select_related('revision__day').first() if rev.stage == 'financial' and rev.status == 'submitted' else None
    readings = []
    for row in rev.readings.all().order_by('id'):
        photo = current_reading_photo(row)
        readings.append({'id': row.id, 'nozzle': row.nozzle_id, 'tank': row.tank_id,
                         'closing': str(row.closing), 'closing_revision': str(row.closing_revision), 'lower_confirmed': row.lower_confirmed, 'opening': str(row.opening) if row.opening is not None else None,
                         'opening_source': row.opening_source_id, 'legacy_tank_reading': row.legacy_tank_reading_id, 'verified_opening': row.verified_opening_id,
                         'opening_gap': row.opening_gap, 'opening_is_current': (False if rev.calculation_reason.startswith('Invalidated by') else (True if row.opening is not None else None)), 'mapping': row.mapping_id,
                         'evidence': list(row.evidence.values_list('id', flat=True)),
                         'current_evidence': [photo.id] if photo else []})
    def fields(qs, names):
        return [{name: (str(getattr(item, name)) if name in ('purchased', 'received', 'quantity', 'amount') else getattr(item, name)) for name in names} for item in qs.all().order_by('id')]

    def financial_fact(fact):
        names = ('id', 'source_fact_id', 'lineage_ambiguous', 'source_link_untrusted', 'financial_effect',
                 'classification', 'field_version_id', 'product_type', 'product_unknown', 'fact_date', 'description',
                 'reference', 'recipient', 'payment_method')
        return {**{name: getattr(fact, name) for name in names},
                'amount': str(fact.amount),
                'field_name': fact.field_version.name if fact.field_version_id else None,
                'lineage_ambiguity_reason': ('A prior source link was not verifiable.' if fact.source_link_untrusted
                                            else 'Historical fact identity was not verifiable.') if fact.lineage_ambiguous else None,
                'evidence': list(fact.evidence.values_list('id', flat=True)),
                'inherited_evidence': inherited_financial_evidence(fact)}

    historical_issues = dict(EvidenceRecovery.objects.filter(
        evidence__revision=rev, action__startswith='historical_',
    ).values_list('evidence_id', 'action'))
    evidence_rows = rev.evidence.values('id', 'reading_id', 'reading_revision', 'reading_closing',
                                       'delivery_id', 'financial_fact_id', 'uploaded_by_id', 'uploaded_at', 'sha256')

    return {'id': rev.id, 'day': rev.day_id, 'trading_date': rev.day.trading_date, 'stage': rev.stage,
            'status': rev.status, 'version': rev.version, 'created_by': rev.created_by_id,
            'created_at': rev.created_at, 'published_at': rev.published_at, 'published_by': rev.published_by_id, 'submitted_by': rev.submitted_by_id, 'submitted_at': rev.submitted_at,
            'deadline': submission_deadline(rev.day.trading_date),
            'late': is_late(rev.day.trading_date, rev.submitted_at) if rev.submitted_at else None,
            'previous_revision': rev.previous_revision_id, 'legacy_entry': rev.legacy_entry_id, 'legacy_lineage_unresolved': bool(not rev.legacy_entry_id and DailyEntry.objects.filter(station=rev.day.station, entry_date=rev.day.trading_date, status='submitted').exists()), 'draft_owner': rev.draft_owner_id or rev.created_by_id, 'correction_reason': rev.correction_reason,
            'equipment_resolution': rev.equipment_resolution_id,
            'handovers': list(rev.handovers.values('id', 'from_user_id', 'to_user_id', 'actor_id', 'reason', 'recorded_at', 'request_key')),
            'financial_lineage_recoveries': list(rev.financial_lineage_recoveries.values('id', 'source_fact_id', 'fact_id', 'actor_id', 'recorded_at', 'action', 'reason')),
            'notes': rev.notes, 'confirmed_none': rev.confirmed_none, 'needs_equipment_review': rev.needs_equipment_review, 'needs_legacy_review': rev.needs_legacy_review, 'equipment_snapshot': rev.equipment_snapshot_id, 'equipment_applicability_known': bool(rev.equipment_snapshot_id or rev.equipment_resolution_id), 'calculation_status': rev.calculation_status, 'calculation_reason': rev.calculation_reason,
            'readings': readings,
            'deliveries': fields(rev.deliveries, ['id', 'tank_id', 'delivery_date', 'purchased', 'received', 'supplier', 'reference']),
            'movements': fields(rev.movements, ['id', 'tank_id', 'kind', 'quantity', 'through_nozzle', 'description']),
            'revenue_review': review_detail(revenue_review) if revenue_review else None,
            'financial_facts': [financial_fact(fact) for fact in rev.financial_facts.select_related('field_version').order_by('id')],
            'evidence': [{**item, 'storage_issue_at_submission': historical_issues.get(item['id'])} for item in evidence_rows]}


def stage_status(day, stage):
    submitted = current(day, stage) if day else None
    draft = day.revisions.filter(stage=stage, status='draft').first() if day else None
    deadline = submission_deadline(day.trading_date) if day else None
    incomplete = bool(submitted and (submitted.needs_equipment_review or submitted.needs_legacy_review))
    state = 'incomplete' if incomplete else ('submitted' if submitted else ('draft' if draft else 'missing'))
    proposals = list(day.revisions.filter(stage=stage, status='proposed').order_by('-id').values_list('id', flat=True)) if day else []
    return {'state': state, 'proposed_revisions': proposals, 'overdue': (not submitted or incomplete) and timezone.now() > deadline if deadline else False,
            'official_revision': submitted.id if submitted and not incomplete else None, 'incomplete_revision': submitted.id if incomplete else None, 'draft_revision': draft.id if draft else None}


class TradingDayView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, trading_date):
        station = station_for(request.user, request=request, review=True)
        day_value = query_date(trading_date)
        day = TradingDay.objects.filter(station=station, trading_date=day_value).first()
        if day is None:
            # Status is useful even when no database row has been created.
            day = TradingDay(station=station, trading_date=day_value)
            statuses = {name: {'state': 'missing', 'overdue': timezone.now() > submission_deadline(day_value), 'official_revision': None, 'draft_revision': None} for name in ('operational', 'financial')}
        else:
            statuses = {name: stage_status(day, name) for name in ('operational', 'financial')}
        legacy_entries = DailyEntry.objects.filter(station=station, entry_date=day_value, status='submitted')
        legacy_entries = legacy_entries.order_by(F('submitted_at').desc(nulls_last=True), '-id')
        legacy = historical_legacy = None
        if not station.operational_cutover:
            legacy = legacy_entries.first()
        elif day_value < station.operational_cutover:
            # Match the legacy detail endpoint's authorization. This reference
            # is kept separate from the fields used to start a stage draft.
            if request.user.role == User.Role.MANAGER:
                legacy_entries = legacy_entries.filter(manager=request.user)
            historical_legacy = legacy_entries.values_list('id', flat=True).first()
        for state in statuses.values():
            state['legacy_source'] = legacy.id if legacy and state['official_revision'] is None else None
        from .financial import pending_reviews
        statuses['financial']['pending_revenue_reviews'] = len(pending_reviews(station, day_value))
        return Response({'id': day.pk, 'trading_date': day_value, 'can_publish_corrections': can_publish_corrections(request.user, station), 'deadline': submission_deadline(day_value), 'stages': statuses,
                         'legacy_entries_exist': bool(legacy), 'legacy_entry': legacy.id if legacy else None,
                         'historical_legacy_entry': historical_legacy})


class ReadingSetupView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, trading_date):
        from ..services.stage_deadlines import LAGOS

        station = station_for(request.user, request=request)
        day = query_date(trading_date)
        resolution = HistoricalEquipmentResolution.objects.filter(station=station, trading_date=day).order_by('-id').first()
        snapshot = EquipmentSnapshot.objects.filter(station=station, effective_from__lte=day).order_by('-effective_from', '-id').first()
        config = resolution or snapshot
        nozzles = Nozzle.objects.filter(pump__station=station)
        tanks = Tank.objects.filter(station=station)
        if config:
            nozzle_ids, tank_ids = config.nozzle_ids, config.tank_ids
        else:
            nozzle_ids = list(nozzles.filter(active=True, pump__active=True).values_list('pk', flat=True))
            tank_ids = list(tanks.filter(active=True).values_list('pk', flat=True))
        preview = StageRevision(day=TradingDay(station=station, trading_date=day), stage='operational')
        openings = []
        draft = StageReading.objects.filter(revision__day__station=station, revision__day__trading_date=day,
                                            revision__status='draft', revision__stage='operational')
        for kind, ids, catalogue in (('nozzle', nozzle_ids, nozzles), ('tank', tank_ids, tanks)):
            retained = draft.exclude(**{f'{kind}__isnull': True}).values_list(f'{kind}_id', flat=True)
            for equipment in catalogue.filter(Q(pk__in=ids) | Q(pk__in=retained)):
                reading = StageReading(revision=preview, **{kind: equipment})
                opening_for(reading, persist=False)
                openings.append({kind: equipment.pk,
                                 'opening': str(reading.opening) if reading.opening is not None else None,
                                 'gap': reading.opening_gap})
        return Response({'nozzle_ids': nozzle_ids, 'tank_ids': tank_ids, 'openings': openings,
                         'equipment_confirmed': bool(config) or day == timezone.localdate(timezone=LAGOS)})


class DraftCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, trading_date, stage):
        station = station_for(request.user, request=request)
        if stage not in ('operational', 'financial'):
            raise Http404
        day_value = query_date(trading_date)
        reason = request.data.get('reason', '')
        expected = request.data.get('expected_official_revision')
        expected_legacy = request.data.get('legacy_entry')
        if not isinstance(reason, str):
            raise ValidationError({'reason': 'Must be text.'})
        with transaction.atomic():
            station = lock_authorized_station(request, station)
            if station.operational_cutover and day_value < station.operational_cutover:
                raise ValidationError({'trading_date': 'This trading date is before the operational cutover.'})
            day = TradingDay.objects.filter(station=station, trading_date=day_value).first()
            latest = current(day, stage) if day else None
            existing = day.revisions.filter(stage=stage, status='draft').first() if day else None
            if existing:
                if (existing.draft_owner_id or existing.created_by_id) != request.user.id:
                    raise ValidationError({'detail': 'Another user owns the existing draft.'})
                if existing.correction_reason != reason or existing.previous_revision_id != expected or (existing.legacy_entry_id != expected_legacy and existing.previous_revision_id is None):
                    raise ValidationError({'detail': 'Existing draft was created with different correction parameters.'})
                return Response(detail(existing))
            from ..services.month_closure import require_open
            require_open(station, day_value, onward=True)
            if day is None:
                day = TradingDay.objects.create(station=station, trading_date=day_value)
            if latest and (not reason.strip() or expected != latest.id):
                raise ValidationError({'detail': 'A correction requires a reason and expected_official_revision matching the current submission.'})
            if not latest and expected is not None:
                raise ValidationError({'expected_official_revision': 'No current revision exists.'})
            legacy = None if station.operational_cutover else DailyEntry.objects.filter(station=station, entry_date=day_value, status=DailyEntry.Status.SUBMITTED).order_by(F('submitted_at').desc(nulls_last=True), '-id').first()
            if latest:
                # Older 0023–0026 stages may predate explicit legacy lineage.
                # Preserve those revisions and require a new, explained link.
                if latest.legacy_entry_id:
                    legacy = latest.legacy_entry
                    if expected_legacy is not None and expected_legacy != legacy.pk:
                        raise ValidationError({'legacy_entry': 'Legacy lineage cannot be changed.'})
                elif legacy and (not reason.strip() or expected_legacy != legacy.pk):
                    raise ValidationError({'legacy_entry': 'This existing stage predates legacy lineage; supply the legacy entry ID and a correction reason.'})
                elif not legacy and expected_legacy is not None:
                    raise ValidationError({'legacy_entry': 'No current legacy submission exists for this date.'})
            elif legacy and (not reason.strip() or expected_legacy != legacy.pk):
                raise ValidationError({'legacy_entry': 'Provide the current legacy entry ID and a correction reason.'})
            elif not legacy and expected_legacy is not None:
                raise ValidationError({'legacy_entry': 'No current legacy submission exists for this date.'})
            rev = StageRevision.objects.create(day=day, stage=stage, created_by=request.user, draft_owner=request.user, previous_revision=latest, legacy_entry=legacy, correction_reason=reason,
                                               confirmed_none=list(latest.confirmed_none) if latest else [])
            # Preserve every source fact; evidence remains on its immutable source.
            if stage == 'financial' and latest:
                for fact in latest.financial_facts.all():
                    StageFinancialFact.objects.create(revision=rev, source_fact=fact, field_version_id=fact.field_version_id, lineage_ambiguous=fact.lineage_ambiguous, financial_effect=fact.financial_effect,
                        classification=fact.classification, amount=fact.amount, product_type=fact.product_type,
                        product_unknown=fact.product_unknown, fact_date=fact.fact_date, description=fact.description, reference=fact.reference,
                        recipient=fact.recipient, payment_method=fact.payment_method)
        return Response(detail(rev), status=201)


class RevisionView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, revision_id):
        station = station_for(request.user, request=request, review=True)
        return Response(detail(authorized_revision(request, revision_id, station=station)))

    def patch(self, request, revision_id):
        serializer = DraftInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        station = station_for(request.user, request=request)
        with transaction.atomic():
            lock_authorized_station(request, station)
            rev = authorized_revision(request, revision_id)
            if rev.status != 'draft' or (rev.draft_owner_id or rev.created_by_id) != request.user.id:
                raise ValidationError({'detail': 'Only the draft creator may edit an unfinished draft.'})
            if rev.version != data['expected_version']:
                raise ValidationError({'expected_version': 'Draft has changed; reload it.'})
            if rev.stage == 'operational' and 'financial_facts' in data or rev.stage == 'financial' and any(k in data for k in ('readings', 'deliveries', 'movements')):
                raise ValidationError({'detail': 'Facts do not belong to this stage.'})
            if 'readings' in data:
                seen = set()
                for item in data['readings']:
                    kind = 'nozzle' if 'nozzle' in item else 'tank'
                    equipment_id = item[kind]
                    if (kind, equipment_id) in seen:
                        raise ValidationError({'readings': 'Duplicate equipment.'})
                    seen.add((kind, equipment_id))
                    valid = Nozzle.objects.filter(pk=equipment_id, pump__station=station).exists() if kind == 'nozzle' else Tank.objects.filter(pk=equipment_id, station=station).exists()
                    if not valid:
                        raise ValidationError({'readings': 'Equipment is not in your station.'})
                    row, _ = StageReading.objects.get_or_create(revision=rev, **{kind + '_id': equipment_id}, defaults={'closing': item['closing']})
                    changed = row.closing != item['closing']
                    if changed:
                        row.closing = item['closing']
                        row.closing_revision = uuid.uuid4()
                    # The answer belongs to the number it was given for.
                    row.lower_confirmed = bool(row.nozzle_id) and item.get('lower_confirmed', row.lower_confirmed and not changed)
                    row.save(update_fields=['closing', 'closing_revision', 'lower_confirmed'])
                removed = rev.readings.exclude(id__in=[r.id for r in rev.readings.all() if (('nozzle', r.nozzle_id) if r.nozzle_id else ('tank', r.tank_id)) in seen])
                if removed.filter(evidence__isnull=False).exists():
                    raise ValidationError({'readings': 'Readings with evidence cannot be removed.'})
                removed.delete()
            for field, model in [('deliveries', StageDelivery), ('movements', StageMovement), ('financial_facts', StageFinancialFact)]:
                if field not in data:
                    continue
                rows = data[field]
                if field == 'financial_facts':
                    configured_fields = applicable_fields(station, rev.day.trading_date).filter(active=True)
                for item in rows:
                    if field == 'financial_facts':
                        field_id = item.pop('field_version', None)
                        source_id = item.pop('source_fact', None)
                        existing_fact = model.objects.filter(pk=item.get('id'), revision=rev).first() if item.get('id') else None
                        if source_id is not None:
                            if not existing_fact or existing_fact.source_fact_id != source_id:
                                raise ValidationError({'financial_facts': 'Existing draft facts cannot be linked or reassigned to a source. Restore historical facts separately.'})
                        if existing_fact and existing_fact.field_version_id:
                            if field_id is not None and field_id != existing_fact.field_version_id:
                                replacement = configured_fields.filter(pk=field_id, key=existing_fact.field_version.key).first()
                                if not can_publish_corrections(request.user, station) or not rev.previous_revision_id or not rev.correction_reason.strip() or not replacement:
                                    raise ValidationError({'financial_facts': 'Only an owner can revise a configured field through a reasoned correction.'})
                                if 'classification' in item and item['classification'] != replacement.classification:
                                    raise ValidationError({'financial_facts': 'Classification must match the configured field.'})
                                item['classification'] = replacement.classification
                                item['field_version_id'] = replacement.id
                            elif 'classification' in item and item['classification'] != existing_fact.classification:
                                raise ValidationError({'financial_facts': 'A configured fact cannot change classification.'})
                            else:
                                item['classification'] = existing_fact.classification
                                item['field_version_id'] = existing_fact.field_version_id
                        elif existing_fact:
                            if field_id and can_publish_corrections(request.user, station) and rev.previous_revision_id and rev.correction_reason.strip() and existing_fact.source_fact_id:
                                replacement = configured_fields.filter(pk=field_id).first()
                                if not replacement or ('classification' in item and item['classification'] != replacement.classification):
                                    raise ValidationError({'financial_facts': 'Choose an active field with its configured classification.'})
                                item['classification'] = replacement.classification
                                item['field_version_id'] = replacement.id
                            elif field_id or ('classification' in item and item['classification'] != existing_fact.classification):
                                raise ValidationError({'financial_facts': 'An existing fact cannot change its classification or field identity.'})
                            else:
                                item['classification'] = existing_fact.classification
                                item['field_version_id'] = None
                        elif field_id:
                            configured = configured_fields.filter(pk=field_id).first()
                            if not configured or ('classification' in item and item['classification'] != configured.classification):
                                raise ValidationError({'financial_facts': 'Choose an active field for this trading date with its configured classification.'})
                            item['classification'] = configured.classification
                            item['field_version_id'] = configured.id
                        elif not item.get('classification'):
                            raise ValidationError({'financial_facts': 'A classification or configured field is required.'})
                        else:
                            item['field_version_id'] = None
                    if 'tank' in item:
                        if not Tank.objects.filter(pk=item['tank'], station=station).exists():
                            raise ValidationError({field: 'Tank is not in your station.'})
                        item['tank_id'] = item.pop('tank')
                retained = []
                for item in rows:
                    row_id = item.pop('id', None)
                    if row_id is None:
                        row = model.objects.create(revision=rev, **item)
                    else:
                        if row_id in retained:
                            raise ValidationError({field: 'Duplicate fact ID.'})
                        row = model.objects.filter(pk=row_id, revision=rev).first()
                        if row is None:
                            raise ValidationError({field: 'Fact does not belong to this draft.'})
                        for key, value in item.items():
                            setattr(row, key, value)
                        row.save()
                    retained.append(row.id)
                removed = model.objects.filter(revision=rev).exclude(pk__in=retained)
                if field == 'deliveries' and StageEvidence.objects.filter(delivery__in=removed).exists():
                    raise ValidationError({field: 'Facts with evidence cannot be removed.'})
                if field == 'financial_facts' and StageEvidence.objects.filter(financial_fact__in=removed).exists():
                    raise ValidationError({field: 'Facts with evidence cannot be removed.'})
                if field == 'financial_facts' and removed.filter(field_version__isnull=False).exists():
                    raise ValidationError({field: 'Configured facts must retain their field identity; correct the amount instead.'})
                if field == 'financial_facts' and removed.filter(source_fact__isnull=False).exists():
                    raise ValidationError({field: 'Correction facts must retain their source lineage; amend the amount explicitly.'})
                removed.delete()
            if 'notes' in data:
                rev.notes = data['notes']
            if 'confirmed_none' in data:
                rev.confirmed_none = validate_confirmed_none(rev.stage, data['confirmed_none'])
            reject_contradictions(rev)
            rev.version += 1
            rev.save(update_fields=['notes', 'confirmed_none', 'version'])
        return Response(detail(rev))


class SubmissionView(APIView):
    permission_classes = [IsAuthenticated]
    approve_proposal = False

    def post(self, request, revision_id):
        station = station_for(request.user, request=request, review=self.approve_proposal)
        rev, replayed = self.record(request, revision_id, station)
        if rev.status == 'proposed':
            return Response({**detail(rev), 'processing': None})
        processing = self.process(request, station, rev, replayed)
        rev.refresh_from_db()
        return Response({**detail(rev), 'processing': processing})

    def process(self, request, station, rev, replayed):
        """Runs after the facts commit, so no failure here can undo the submission."""
        from ..services.processing import not_calculated, outstanding_dates, stored_outcome
        day = rev.day.trading_date
        try:
            # A repeated submission only finishes work the first one left behind.
            if replayed and not outstanding_dates(station, start=day).exists():
                return stored_outcome(station, day)
            return process_submitted_stage(rev, request.user, publishing=self.approve_proposal)
        except Http404:
            reason = 'Your station access changed; the record is saved and its calculation is still pending.'
            return {stage: not_calculated('pending', reason) for stage in ('physical', 'financial')}
        except Exception:
            logger.exception('Downstream stage processing failed for %s', rev.pk)
            try:
                with transaction.atomic():
                    lock_authorized_station(request, station, review=self.approve_proposal)
                    from ..services.month_closure import require_open
                    require_open(station, day)
                    StageRevision.objects.filter(pk=rev.pk, calculation_reason=RESULTS_KEPT_SEPARATELY).update(
                        calculation_status='unavailable', calculation_reason=PROCESSING_FAILED)
            except (Http404, ClosedAccountingMonth):
                pass
            return {stage: not_calculated('failed', PROCESSING_FAILED) for stage in ('physical', 'financial')}

    def record(self, request, revision_id, station):
        """Make the revision official (or a proposal). Returns it and whether this was a replay."""
        with transaction.atomic():
            station = (lock_authorized_station(request, station, review=True) if self.approve_proposal
                       else lock_authorized_station(request, station))
            rev = authorized_revision(request, revision_id, station=station)
            if self.approve_proposal:
                if not station.operational_cutover or not can_publish_corrections(request.user, station):
                    raise Http404
                if rev.status == 'submitted' and rev.published_by_id == request.user.id:
                    return rev, True
                if rev.status != 'proposed':
                    raise Http404
            else:
                if rev.status in ('submitted', 'proposed'):
                    if rev.submitted_by_id != request.user.id:
                        raise Http404
                    return rev, True
                if (rev.draft_owner_id or rev.created_by_id) != request.user.id:
                    raise Http404
            if station.operational_cutover and rev.day.trading_date < station.operational_cutover:
                raise ValidationError({'trading_date': 'This trading date is before the operational cutover.'})
            from ..services.month_closure import require_open
            require_open(station, rev.day.trading_date, onward=True)
            if request.data.get('expected_version') != rev.version:
                raise ValidationError({'expected_version': 'Draft has changed; reload it.'})
            latest = current(rev.day, rev.stage)
            if (latest.id if latest else None) != rev.previous_revision_id:
                raise ValidationError({'detail': 'Official revision has changed; create a new correction.'})
            if rev.previous_revision_id and not rev.correction_reason.strip():
                raise ValidationError({'reason': 'A correction requires an explicit reason.'})
            if rev.stage == 'operational':
                # Only enforce a dated observed snapshot. Older activation states
                # cannot be recovered from legacy current-state booleans.
                from ..services.stage_deadlines import LAGOS
                today = timezone.localdate(timezone=LAGOS)
                snapshot = EquipmentSnapshot.objects.filter(station=station, effective_from__lte=rev.day.trading_date).order_by('-effective_from', '-id').first()
                resolution = HistoricalEquipmentResolution.objects.filter(station=station, trading_date=rev.day.trading_date).order_by('-id').first()
                if resolution is None and snapshot is None:
                    # No list was saved for this date. The manager records what is there
                    # now rather than waiting for the owner; an owner's list still wins.
                    snapshot = capture_equipment_snapshot(station, request.user, rev.day.trading_date, current_sizes=rev.day.trading_date == today)
                    if rev.day.trading_date != today and not (snapshot.nozzle_ids and snapshot.tank_ids):
                        raise ValidationError({'equipment': 'This station has no pumps and tanks in Omesh yet. The draft and evidence remain saved.'})
                rev.equipment_snapshot = snapshot if resolution is None else None
                rev.equipment_resolution = resolution
                config = resolution or snapshot
                required_nozzles = set(config.nozzle_ids)
                required_tanks = set(config.tank_ids)
                rows = list(rev.readings.select_related('nozzle__pump').all())
                if required_nozzles - {r.nozzle_id for r in rows} or required_tanks - {r.tank_id for r in rows}:
                    raise ValidationError({'readings': 'All active nozzles and tanks require closing readings.'})
                if any((r.nozzle_id is not None and r.nozzle_id not in required_nozzles) or (r.tank_id is not None and r.tank_id not in required_tanks) for r in rows):
                    raise ValidationError({'readings': 'A reading refers to equipment not active in the dated configuration.'})
                # Fuel on a tank not listed as in use is accepted; the owner is told (services.attention).
                if station.operational_cutover:
                    if not required_nozzles or not required_tanks:
                        raise ValidationError({'equipment': 'Confirm the applicable nozzles and tanks before the pilot.'})
                    if rev.day.trading_date != station.operational_cutover and not official_revisions(station).filter(
                        stage='operational', day__trading_date=station.operational_cutover,
                    ).exists():
                        raise ValidationError({'readings': 'Submit the cutover trading day before subsequent operational records.'})
                current_ids = set()
                for row in rows:
                    photo = current_reading_photo(row)
                    if photo is None:
                        raise ValidationError({'evidence': 'Each reading requires an accessible, unaltered photograph.'})
                    verify_stored_evidence(photo)
                    current_ids.add(photo.pk)

                for evidence in rev.evidence.exclude(pk__in=current_ids):
                    if not evidence.reading_id or evidence.delivery_id or evidence.financial_fact_id:
                        verify_stored_evidence(evidence)
                        continue
                    try:
                        verify_stored_evidence(evidence)
                    except (EvidenceMissing, EvidenceConflict, EvidenceStorageUnavailable) as exc:
                        action = {
                            EvidenceMissing: 'historical_missing',
                            EvidenceConflict: 'historical_corrupt',
                            EvidenceStorageUnavailable: 'historical_unavailable',
                        }[type(exc)]
                        if not evidence.recoveries.filter(action=action).exists():
                            EvidenceRecovery.objects.create(evidence=evidence, actor=request.user, action=action)
                for row in rows:
                    opening_for(row)
                    if rev.day.trading_date == station.operational_cutover and not row.verified_opening_id:
                        raise ValidationError({'readings': 'Every applicable nozzle and tank needs a verified cutover opening.'})
                reject_backwards_meters(rows)
                if not self.approve_proposal:
                    require_answers(rev)
            else:
                from ..services.financial_submission import validate_financial_submission
                # A proposal made before answers were required cannot be edited, so
                # publishing it leaves any gap visible instead of blocking it.
                validate_financial_submission(rev, station, require_answers=not self.approve_proposal)
            proposal = (station.operational_cutover and rev.previous_revision_id and
                        not self.approve_proposal and not can_publish_corrections(request.user, station))
            rev.status = 'proposed' if proposal else 'submitted'
            if self.approve_proposal:
                rev.published_at = timezone.now()
                rev.published_by = request.user
            else:
                rev.submitted_at = timezone.now()
                rev.submitted_by = request.user
            rev.version += 1
            rev.save(update_fields=['status', 'submitted_at', 'submitted_by', 'published_at', 'published_by',
                                    'version', 'equipment_snapshot', 'equipment_resolution'])
            if proposal:
                return rev, False
            from ..services.financial_review import capture_review
            capture_review(rev)
            invalidate_after_revision(rev)
        return rev, False


class FinancialLineageRecoveryView(APIView):
    """Restore missing facts in correction drafts created before lineage support."""
    permission_classes = [IsAuthenticated]

    def post(self, request, revision_id):
        class Input(serializers.Serializer):
            expected_version = serializers.IntegerField(min_value=1)
            source_fact = serializers.IntegerField(min_value=1)
        payload = Input(data=request.data); payload.is_valid(raise_exception=True)
        station = station_for(request.user, request=request)
        with transaction.atomic():
            lock_authorized_station(request, station)
            rev = authorized_revision(request, revision_id)
            if rev.stage != 'financial' or (rev.draft_owner_id or rev.created_by_id) != request.user.id:
                raise Http404
            source = StageFinancialFact.objects.filter(pk=payload.validated_data['source_fact'], revision_id=rev.previous_revision_id).first()
            if not source:
                raise ValidationError({'source_fact': 'Choose a fact from the previous official revision.'})
            event = FinancialLineageRecovery.objects.filter(revision=rev, source_fact=source, action='restored').select_related('fact').first()
            if event:
                if event.fact.revision_id != rev.id or event.fact.source_fact_id != source.id:
                    raise ValidationError({'source_fact': 'Recorded recovery is inconsistent; owner review is required.'})
                return Response({**detail(rev), 'lineage_recovery_id': event.pk, 'replayed': True})
            if rev.status != 'draft':
                raise Http404
            if rev.version != payload.validated_data['expected_version']:
                raise ValidationError({'expected_version': 'Draft has changed; reload it.'})
            if rev.financial_facts.filter(source_fact=source).exists():
                raise ValidationError({'source_fact': 'This source is already represented.'})
            names = ('classification', 'field_version_id', 'amount', 'product_type', 'product_unknown', 'fact_date', 'description', 'reference', 'recipient', 'payment_method')
            fact = StageFinancialFact.objects.create(revision=rev, source_fact=source, lineage_ambiguous=source.lineage_ambiguous, financial_effect=source.financial_effect, **{name: getattr(source, name) for name in names})
            event = FinancialLineageRecovery.objects.create(revision=rev, source_fact=source, fact=fact,
                actor=request.user, action='restored', reason=rev.correction_reason)
            rev.version += 1
            rev.save(update_fields=['version'])
        return Response({**detail(rev), 'lineage_recovery_id': event.pk, 'replayed': False})


class RevisionHistoryView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, trading_date, stage):
        station = station_for(request.user, request=request, review=True)
        if stage not in ('operational', 'financial'):
            raise Http404
        rows = StageRevision.objects.filter(day__station=station, day__trading_date=query_date(trading_date), stage=stage).select_related('day').order_by('-created_at', '-id')
        return Response([detail(row) for row in rows])


class EvidenceMissing(APIException):
    status_code = 409
    default_detail = 'Evidence file is missing. Restore it using the original matching file.'
    default_code = 'evidence_missing'


class EvidenceConflict(APIException):
    status_code = 409
    default_detail = 'Stored evidence does not match its original hash; it cannot be overwritten.'
    default_code = 'evidence_conflict'


class EvidenceStorageUnavailable(APIException):
    status_code = 503
    default_detail = 'Evidence storage is temporarily unavailable; retry later.'
    default_code = 'evidence_storage_unavailable'


def verify_evidence_file(storage, name, expected_hash, evidence_id):
    """Return whether a named file exists and matches; storage errors are distinct."""
    if not name:
        return False
    try:
        if not storage.exists(name):
            return False
        digest = hashlib.sha256()
        with storage.open(name, 'rb') as stored:
            for chunk in iter(lambda: stored.read(65536), b''):
                digest.update(chunk)
    except FileNotFoundError:
        return False
    except Exception:
        logger.exception('Evidence storage verification failed for evidence %s', evidence_id)
        raise EvidenceStorageUnavailable()
    if digest.hexdigest() != expected_hash:
        raise EvidenceConflict()
    return True


def verify_stored_evidence(evidence):
    """Find verified original bytes without changing the submitted record."""
    storage = evidence.file.storage
    names = [evidence.file.name]
    names.extend(evidence.recoveries.filter(action='restored').order_by('-id').values_list('storage_name', flat=True))
    corrupt = False
    for name in names:
        try:
            if verify_evidence_file(storage, name, evidence.sha256, evidence.pk):
                return name
        except EvidenceConflict:
            corrupt = True
    if corrupt:
        raise EvidenceConflict()
    raise EvidenceMissing()



class EvidenceView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, revision_id):
        station = station_for(request.user, request=request)
        try:
            key = uuid.UUID(request.data.get('idempotency_key', ''))
            reading_id = int(request.data['reading']) if request.data.get('reading') else None
            delivery_id = int(request.data['delivery']) if request.data.get('delivery') else None
            financial_fact_id = int(request.data['financial_fact']) if request.data.get('financial_fact') else None
            if sum(bool(value) for value in (reading_id, delivery_id, financial_fact_id)) > 1:
                raise ValueError('Evidence can reference a reading or delivery, not both.')
        except (ValueError, TypeError):
            raise ValidationError({'detail': 'Provide a UUID idempotency_key and valid reading ID.'})
        reading_revision = None
        if reading_id:
            try:
                reading_revision = serializers.UUIDField().run_validation(request.data.get('reading_revision'))
            except ValidationError as exc:
                raise ValidationError({'reading_revision': exc.detail}) from exc
        image = request.FILES.get('image')
        image_field = serializers.ImageField()
        if not image:
            raise ValidationError({'image': 'A photograph is required.'})
        if image.size > 10 * 1024 * 1024:
            raise ValidationError({'image': 'Provide a file of at most 10 MiB.'})
        digest = hashlib.sha256()
        for chunk in image.chunks():
            digest.update(chunk)
        image.seek(0)
        saved_name = None
        try:
            with transaction.atomic():
                lock_authorized_station(request, station)
                rev = authorized_revision(request, revision_id)
                existing = rev.evidence.filter(request_key=key).first()
                replay_after_submit = reading_id and existing and rev.status == 'submitted' and rev.submitted_by_id == request.user.id
                if not replay_after_submit and (rev.status != 'draft' or (rev.draft_owner_id or rev.created_by_id) != request.user.id):
                    raise Http404
                if rev.stage == 'financial' and (reading_id or delivery_id) or rev.stage == 'operational' and financial_fact_id:
                    raise ValidationError({'detail': 'Financial evidence cannot refer to an operational reading or delivery.'})
                if rev.stage == 'operational' and not delivery_id:
                    try:
                        image_field.run_validation(image)
                    except DjangoValidationError as exc:
                        raise ValidationError({'image': exc.messages})
                    image.seek(0)
                reading = None
                if reading_id:
                    reading = rev.readings.filter(pk=reading_id).first()
                    if reading is None:
                        raise ValidationError({'reading': 'Reading must belong to this draft.'})
                    if reading.closing_revision != reading_revision:
                        raise EvidenceConflict('The closing reading changed. Select a photo for the current reading.')
                if existing:
                    if existing.reading_revision != reading_revision or existing.sha256 != digest.hexdigest() or existing.reading_id != reading_id or existing.delivery_id != delivery_id or existing.financial_fact_id != financial_fact_id or existing.uploaded_by_id != request.user.id:
                        raise ValidationError({'idempotency_key': 'Key already used for different evidence.'})
                    verify_stored_evidence(existing)
                    return Response({'id': existing.pk, 'replayed': True})
                if delivery_id and not rev.deliveries.filter(pk=delivery_id).exists():
                    raise ValidationError({'delivery': 'Delivery must belong to this draft.'})
                if financial_fact_id and not rev.financial_facts.filter(pk=financial_fact_id).exists():
                    raise ValidationError({'financial_fact': 'Financial fact must belong to this draft.'})
                evidence = StageEvidence(revision=rev, reading=reading, reading_revision=reading_revision,
                                         reading_closing=reading.closing if reading else None, delivery_id=delivery_id, financial_fact_id=financial_fact_id, uploaded_by=request.user, request_key=key, sha256=digest.hexdigest())
                try:
                    evidence.file.save(f'{uuid.uuid4().hex}-{image.name[-40:]}', image, save=False)
                except Exception:
                    logger.exception('Evidence upload write failed')
                    raise EvidenceStorageUnavailable()
                saved_name = evidence.file.name
                try:
                    if not verify_evidence_file(evidence.file.storage, saved_name, digest.hexdigest(), None):
                        raise EvidenceStorageUnavailable('Upload could not be verified; retry later.')
                except EvidenceConflict:
                    raise EvidenceStorageUnavailable('Upload could not be verified; retry later.')
                evidence.save()
        except Exception:
            if saved_name:
                try:
                    evidence.file.storage.delete(saved_name)
                except Exception:
                    logger.exception('Could not clean up unrecorded upload')
            raise
        return Response({'id': evidence.pk, 'replayed': False}, status=201)


class EvidenceRecoveryView(APIView):
    """Restore identical bytes without changing a submitted evidence record."""
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def get(self, request, evidence_id):
        station = station_for(request.user, request=request)
        evidence = StageEvidence.objects.filter(pk=evidence_id, revision__day__station=station).first()
        if evidence is None:
            raise Http404
        return Response(list(evidence.recoveries.order_by('id').values('id', 'actor_id', 'recorded_at', 'action')))

    def post(self, request, evidence_id):
        station = station_for(request.user, request=request)
        image = request.FILES.get('image')
        if not image:
            raise ValidationError({'image': 'Provide the original file.'})
        digest = hashlib.sha256()
        for chunk in image.chunks():
            digest.update(chunk)
        image.seek(0)
        with transaction.atomic():
            lock_authorized_station(request, station)
            evidence = StageEvidence.objects.select_related('revision').filter(pk=evidence_id, revision__day__station=station).first()
            if evidence is None:
                raise Http404
            rev = evidence.revision
            is_owner = request.user.role == User.Role.OWNER
            is_draft_owner = rev.status == 'draft' and (rev.draft_owner_id or rev.created_by_id) == request.user.id
            if not is_owner and not is_draft_owner:
                raise Http404
            if digest.hexdigest() != evidence.sha256:
                raise EvidenceConflict('The supplied file does not match the original evidence hash.')
            storage_name = ''
            try:
                verify_stored_evidence(evidence)
                action = 'verified_existing'
            except (EvidenceMissing, EvidenceConflict):
                storage = evidence.file.storage
                # A new unpredictable path avoids overwriting the original or
                # any unrelated object, including on overwrite-enabled stores.
                name = f'stage_evidence_recovery/{evidence.pk}/{uuid.uuid4().hex}'
                try:
                    storage_name = storage.save(name, image)
                except Exception:
                    logger.exception('Evidence recovery write failed for evidence %s', evidence.pk)
                    raise EvidenceStorageUnavailable()
                try:
                    try:
                        if not verify_evidence_file(storage, storage_name, evidence.sha256, evidence.pk):
                            raise EvidenceStorageUnavailable('Recovery write could not be verified; retry later.')
                    except EvidenceConflict:
                        raise EvidenceStorageUnavailable('Recovery write could not be verified; retry later.')
                except Exception:
                    try:
                        storage.delete(storage_name)
                    except Exception:
                        logger.exception('Could not clean up unverified recovery for evidence %s', evidence.pk)
                    raise
                action = 'restored'
            try:
                event = EvidenceRecovery.objects.create(evidence=evidence, actor=request.user, action=action, storage_name=storage_name)
            except Exception:
                if storage_name:
                    try:
                        evidence.file.storage.delete(storage_name)
                    except Exception:
                        logger.exception('Could not clean up unrecorded recovery for evidence %s', evidence.pk)
                raise
        return Response({'id': evidence.pk, 'recovered': action == 'restored', 'audit_id': event.pk})


class EvidenceDownloadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, evidence_id):
        station = station_for(request.user, request=request, review=True)
        evidence = StageEvidence.objects.filter(pk=evidence_id, revision__day__station=station).first()
        if evidence is None:
            raise Http404
        name = verify_stored_evidence(evidence)
        try:
            stream = evidence.file.storage.open(name, 'rb')
        except FileNotFoundError:
            raise EvidenceMissing()
        except Exception:
            logger.exception('Evidence storage download failed for evidence %s', evidence.pk)
            raise EvidenceStorageUnavailable()
        response = FileResponse(stream, as_attachment=True, filename=evidence.file.name.rsplit('/', 1)[-1] or 'evidence')
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response

    def delete(self, request, evidence_id):
        station = station_for(request.user, request=request)
        with transaction.atomic():
            lock_authorized_station(request, station)
            evidence = StageEvidence.objects.select_related('revision').filter(pk=evidence_id, revision__day__station=station).first()
            if evidence is None or evidence.revision.status != 'draft' or (evidence.revision.draft_owner_id or evidence.revision.created_by_id) != request.user.id:
                raise Http404
            if evidence.reading_id and (
                current_reading_photo(evidence.reading) != evidence or
                evidence.reading.evidence.exclude(pk=evidence.pk).exists()
            ):
                raise EvidenceConflict('Reading retakes and earlier photographs are retained in the audit history.')
            if evidence.recoveries.exists():
                raise EvidenceConflict('Evidence with recovery history cannot be deleted.')
            storage, name = evidence.file.storage, evidence.file.name
            evidence.delete()
            transaction.on_commit(lambda: storage.delete(name), robust=True)
        return Response(status=204)


class OfficialView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, trading_date, stage):
        station = station_for(request.user, request=request, review=True)
        if stage not in ('operational', 'financial'):
            raise Http404
        rev = official_revisions(station).filter(day__trading_date=query_date(trading_date), stage=stage).select_related('day').first()
        if rev is None:
            raise Http404
        return Response(detail(rev))


class HistoricalEquipmentView(APIView):
    """Owner attestations apply only to the stated day; they never backfill history."""
    permission_classes = [IsAuthenticated]

    def get(self, request, trading_date):
        station = station_for(request.user, request=request)
        day = query_date(trading_date)
        rows = HistoricalEquipmentResolution.objects.filter(station=station, trading_date=day).order_by('-id')
        return Response(list(rows.values('id', 'trading_date', 'nozzle_ids', 'tank_ids', 'reason', 'recorded_by_id', 'recorded_at', 'supersedes_id')))

    def post(self, request, trading_date):
        station = station_for(request.user, request=request, write=True)
        day = query_date(trading_date)
        from ..services.stage_deadlines import LAGOS
        if day >= timezone.localdate(timezone=LAGOS):
            raise ValidationError({'date': 'Historical attestations apply to past trading dates only.'})
        class Input(serializers.Serializer):
            nozzle_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), allow_empty=True)
            tank_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), allow_empty=True)
            reason = serializers.CharField(allow_blank=False, trim_whitespace=True)
            expected_revision = serializers.IntegerField(required=False, allow_null=True, min_value=1)
        data = Input(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        for name in ('nozzle_ids', 'tank_ids'):
            if len(values[name]) != len(set(values[name])):
                raise ValidationError({name: 'Duplicate equipment IDs are not allowed.'})
        with transaction.atomic():
            lock_authorized_station(request, station)
            from ..services.month_closure import require_open
            require_open(station, day, onward=True)
            if StageRevision.objects.filter(day__station=station, day__trading_date=day, stage='operational', status='submitted', needs_equipment_review=False, needs_legacy_review=False).exists():
                raise ValidationError({'detail': 'An operational submission already exists; historical configuration cannot be changed.'})
            latest = HistoricalEquipmentResolution.objects.filter(station=station, trading_date=day).order_by('-id').first()
            if values.get('expected_revision') != (latest.pk if latest else None):
                raise ValidationError({'expected_revision': 'Equipment attestation changed; reload before editing.'})
            if Nozzle.objects.filter(pump__station=station, id__in=values['nozzle_ids']).count() != len(values['nozzle_ids']):
                raise ValidationError({'nozzle_ids': 'All nozzles must belong to this station.'})
            if Tank.objects.filter(station=station, id__in=values['tank_ids']).count() != len(values['tank_ids']):
                raise ValidationError({'tank_ids': 'All tanks must belong to this station.'})
            obj = HistoricalEquipmentResolution.objects.create(station=station, trading_date=day, nozzle_ids=values['nozzle_ids'], tank_ids=values['tank_ids'], reason=values['reason'], recorded_by=request.user, supersedes=latest)
        return Response({'id': obj.id, 'trading_date': day, 'nozzle_ids': obj.nozzle_ids, 'tank_ids': obj.tank_ids, 'reason': obj.reason, 'recorded_by': obj.recorded_by_id, 'recorded_at': obj.recorded_at, 'supersedes': obj.supersedes_id}, status=201)


class DraftHandoverView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, revision_id):
        station = station_for(request.user, request=request, write=True)
        class Input(serializers.Serializer):
            manager = serializers.IntegerField(min_value=1)
            reason = serializers.CharField(allow_blank=False, trim_whitespace=True)
            expected_version = serializers.IntegerField(min_value=1)
            idempotency_key = serializers.UUIDField()
        data = Input(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        with transaction.atomic():
            lock_authorized_station(request, station)
            rev = authorized_revision(request, revision_id)
            existing = DraftHandover.objects.filter(revision=rev, request_key=values['idempotency_key']).first()
            if existing:
                if existing.to_user_id != values['manager'] or existing.reason != values['reason'] or existing.actor_id != request.user.id:
                    raise ValidationError({'idempotency_key': 'Key is already used for a different handover.'})
                return Response(detail(rev))
            if rev.status != 'draft':
                raise ValidationError({'detail': 'Only drafts can be handed over.'})
            if rev.version != values['expected_version']:
                raise ValidationError({'expected_version': 'Draft has changed; reload before handover.'})
            manager = User.objects.select_for_update(no_key=True).filter(
                pk=values['manager'], role=User.Role.MANAGER
            ).first()
            if manager is None or not can_access_station(manager, station):
                raise ValidationError({'manager': 'Choose an active manager assigned to this station.'})
            old_owner = rev.draft_owner or rev.created_by
            if old_owner.pk == manager.pk:
                raise ValidationError({'manager': 'This manager already owns the draft.'})
            DraftHandover.objects.create(revision=rev, from_user=old_owner, to_user=manager, actor=request.user, reason=values['reason'], request_key=values['idempotency_key'])
            rev.draft_owner = manager
            rev.version += 1
            rev.save(update_fields=['draft_owner', 'version'])
        return Response(detail(rev))
