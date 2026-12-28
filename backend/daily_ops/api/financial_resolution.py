import hashlib
import json
import logging
from decimal import Decimal
from django.db import transaction
from django.http import Http404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..models import FinancialAmbiguityResolution, FinancialCalculation, StageFinancialFact, StageRevision
from ..services.financial import calculate_day
from ..services.processing import process_following
from ..services.financial_review import capture_review
from ..services.stages import official_revisions, invalidate_after_revision
from ..services.financial_submission import validate_financial_submission
from ..services.financial_impact import capture_impact, recover_impact, verified_impact, UNVERIFIED_REASON
from ..services.financial_impact_provenance_v1 import validate_impact
from ..services.month_closure import ClosedAccountingMonth
from .foundation import lock_authorized_station, station_for, query_date
from .stages import detail as stage_detail

logger = logging.getLogger(__name__)


class DecisionInput(serializers.Serializer):
    fact_id = serializers.IntegerField(min_value=1)
    decision = serializers.ChoiceField(choices=['independent', 'duplicate', 'superseded'])
    reason = serializers.CharField(allow_blank=False, trim_whitespace=True)


class ResolutionInput(serializers.Serializer):
    expected_revision = serializers.IntegerField(min_value=1)
    idempotency_key = serializers.UUIDField()
    reason = serializers.CharField(allow_blank=False, trim_whitespace=True)
    decisions = DecisionInput(many=True, allow_empty=False)

    def validate_decisions(self, decisions):
        ids = [row['fact_id'] for row in decisions]
        if len(ids) != len(set(ids)): raise serializers.ValidationError('Each fact may be resolved only once.')
        return decisions


def resolution_detail(row):
    def result(calc):
        return {'id':calc.id,'status':calc.status,'reasons':calc.payload.get('reasons', []),'station':calc.payload.get('station'), 'cash':calc.payload.get('cash'),
                **({'note':'Not reliable: pump figures rest on an impossible meter reading.'} if (calc.payload.get('station') or {}).get('reading_impossible') else {})} if calc else None
    verified = row.result_calculation_id and verified_impact(row, row.result_calculation)
    valid_snapshot = validate_impact(row)
    status = ('complete' if row.result_calculation.status == 'available' else 'partial') if verified else ('unavailable' if row.result_calculation_id or not valid_snapshot else row.impact_recovery_status)
    reason = (UNVERIFIED_REASON if row.result_calculation_id and not verified else
              row.impact_recovery_reason or ('Original resolution impact inputs are missing or inconsistent.' if not valid_snapshot else ''))
    return {'id':row.id,'station':row.station_id,'previous_revision':row.previous_revision_id,
            'revision':row.revision_id,'actor':row.actor_id,'recorded_at':row.recorded_at,'reason':row.revision.correction_reason,
            'idempotency_key':str(row.request_key),'decisions':row.decisions,
            'impact_recovery':{'status':status,'reason':reason,'at':row.impact_recovery_at,'by':row.impact_recovery_by_id},
            'financial_impact':{'before':result(row.previous_calculation),'after':result(row.result_calculation) if verified else None}}


class FinancialAmbiguityResolutionView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, trading_date):
        station, day = station_for(request.user, request=request, write=True), query_date(trading_date)
        rows = FinancialAmbiguityResolution.objects.filter(station=station, revision__day__trading_date=day).order_by('-id')
        if request.query_params.get('history') == 'true': return Response([resolution_detail(row) for row in rows])
        rev = official_revisions(station).filter(stage='financial',day__trading_date=day).first()
        return Response({'trading_date':day, 'official_revision':rev.id if rev else None,
                         'submission':stage_detail(rev) if rev else None,
                         'resolutions':[resolution_detail(row) for row in rows]})

    def post(self, request, trading_date):
        station, day = station_for(request.user, request=request, write=True), query_date(trading_date)
        inp = ResolutionInput(data=request.data); inp.is_valid(raise_exception=True)
        data = inp.validated_data
        decisions = sorted(data['decisions'], key=lambda row: row['fact_id'])
        body = {'date':day.isoformat(), 'expected_revision':data['expected_revision'], 'reason':data['reason'], 'decisions':decisions}
        fingerprint = hashlib.sha256(json.dumps(body,sort_keys=True,separators=(',', ':')).encode()).hexdigest()
        with transaction.atomic():
            lock_authorized_station(request, station)
            existing = FinancialAmbiguityResolution.objects.filter(station=station,request_key=data['idempotency_key']).first()
            if existing:
                if existing.actor_id != request.user.id or existing.fingerprint != fingerprint:
                    raise serializers.ValidationError({'idempotency_key':'Key already belongs to a different request.'})
                record, created = existing, False
            else:
                from ..services.month_closure import require_open
                require_open(station, day, onward=True)
                previous = official_revisions(station).filter(stage='financial',day__trading_date=day).select_related('day').first()
                if not previous or previous.pk != data['expected_revision']:
                    raise serializers.ValidationError({'expected_revision':'Official financial submission changed; reload it.'})
                if StageRevision.objects.filter(day=previous.day,stage='financial',status='draft').exists():
                    raise serializers.ValidationError({'detail':'An unfinished financial correction exists; complete it before resolving ambiguity.'})
                facts = list(previous.financial_facts.select_related('field_version').order_by('id'))
                previous_calculation = FinancialCalculation.objects.filter(station=station,trading_date=day,current=True,financial_revision=previous).first()
                by_id = {fact.id:fact for fact in facts}
                for item in decisions:
                    fact = by_id.get(item['fact_id'])
                    if not fact or not fact.lineage_ambiguous or fact.financial_effect != 'included':
                        raise serializers.ValidationError({'decisions':'Every fact must be an unresolved, included fact of the official revision.'})
                selected = {item['fact_id']:item for item in decisions}
                revised = StageRevision.objects.create(day=previous.day, stage='financial',status='draft',
                    created_by=request.user,draft_owner=request.user,
                    previous_revision=previous,legacy_entry=previous.legacy_entry,correction_reason=data['reason'],
                    confirmed_none=list(previous.confirmed_none))
                audit = []
                for fact in facts:
                    choice = selected.get(fact.id)
                    effect = ('included' if choice['decision']=='independent' else 'excluded') if choice else fact.financial_effect
                    new = StageFinancialFact.objects.create(revision=revised, source_fact=fact,field_version_id=fact.field_version_id,
                        classification=fact.classification,amount=fact.amount,product_type=fact.product_type,product_unknown=fact.product_unknown,fact_date=fact.fact_date,
                        description=fact.description,reference=fact.reference,recipient=fact.recipient,payment_method=fact.payment_method,
                        financial_effect=effect,lineage_ambiguous=False if choice else fact.lineage_ambiguous)
                    if choice:
                        change = Decimal('0') if effect == 'included' else -fact.amount
                        audit.append({'fact_id':fact.id,'result_fact_id':new.id,'decision':choice['decision'],'reason':choice['reason'],
                            'original':{'classification':fact.classification,'amount':str(fact.amount),'product_type':fact.product_type,
                                        'field_version':fact.field_version_id,'source_fact':fact.source_fact_id,
                                        'lineage_ambiguous':fact.lineage_ambiguous,'source_link_untrusted':fact.source_link_untrusted,
                                        'financial_effect':fact.financial_effect},
                            'result_financial_effect':effect,
                            'change_from_recorded_inclusion':str(change),
                            'sales_change_from_recorded_inclusion':str(change if fact.classification in {'gross_cash_sales','pos_sales','sales_transfer','credit_sales'} else Decimal('0')),
                            'expense_change_from_recorded_inclusion':str(change if fact.classification == 'expense' else Decimal('0')),
                            'cash_expense_change_from_recorded_inclusion':str(change if fact.classification == 'expense' and fact.payment_method.strip().lower() == 'cash' else Decimal('0')),
                            'prior_true_impact':'unknown'})
                # A resolution can reveal missing mandatory data, but it cannot
                # bypass lineage, classification or evidence verification.
                validate_financial_submission(revised, station, require_mandatory=False)
                revised.status = 'submitted'
                revised.submitted_by = request.user
                revised.submitted_at = timezone.now()
                revised.save(update_fields=['status', 'submitted_by', 'submitted_at'])
                frozen, impact_op, impact_physical, capture_reason = capture_impact(station,day,revised)
                capture_review(revised)
                invalidate_after_revision(revised)
                record = FinancialAmbiguityResolution.objects.create(station=station,previous_revision=previous,revision=revised,
                    previous_calculation=previous_calculation,actor=request.user,request_key=data['idempotency_key'],fingerprint=fingerprint,decisions=audit,
                    impact_snapshot=frozen,impact_operational_revision=impact_op,impact_physical_calculation=impact_physical,
                    impact_recovery_status='pending' if frozen else 'unavailable',impact_recovery_reason=capture_reason,
                    impact_recovery_at=timezone.now() if not frozen else None,impact_recovery_by=request.user if not frozen else None)
                created = True
        following = None
        # Calculation is downstream: failure must not undo the submitted resolution.
        current = official_revisions(station).filter(stage='financial',day__trading_date=day).first()
        if current and current.pk == record.revision_id:
            try:
                calculation, _ = calculate_day(station,day,request.user)
                if calculation.financial_revision_id != record.revision_id:
                    outcome = {'status':'superseded','reason':'A later financial revision is official.'}
                else:
                    record.refresh_from_db()
                    outcome = {'status':calculation.status,'id':calculation.id}
                    following = process_following(station,day,request.user)
            except ClosedAccountingMonth as exc:
                outcome = {'status': 'blocked_closed_period', 'reason': str(exc.detail)}
            except Http404:
                outcome = {'status': 'unavailable', 'reason': 'Station access changed after the resolution was saved.'}
            except Exception:
                logger.exception('Financial recalculation after ambiguity resolution failed')
                outcome = {'status':'unavailable','reason':'Resolution was saved; retry financial recalculation.'}
        else:
            outcome = {'status':'superseded','reason':'A later financial revision is official.'}
        return Response({**resolution_detail(record),'replayed':not created,'calculation':outcome,'following':following},status=201 if created else 200)


class FinancialResolutionImpactRecoveryView(APIView):
    """Owner retry for the exact frozen historical resolution, never current results."""
    permission_classes = [IsAuthenticated]

    def post(self, request, resolution_id):
        station = station_for(request.user, request=request, write=True)
        record, result, created = recover_impact(station, resolution_id, request.user)
        if not record:
            raise Http404
        return Response({**resolution_detail(record), 'replayed':not created}, status=201 if created else 200)
