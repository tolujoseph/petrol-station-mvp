"""Station-scoped immutable bank deposit and allocation capture."""
import hashlib
import json
from decimal import Decimal
from django.db import transaction
from django.http import Http404
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..models import BankDeposit, BankAllocation
from .business_dates import BusinessDateField
from .foundation import lock_authorized_station, query_date, station_for
from ..services.month_closure import require_open
from ..services.access import can_publish_corrections


class AllocationInput(serializers.Serializer):
    trading_date = BusinessDateField()
    amount = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal('0.01'))
    product_type = serializers.ChoiceField(choices=['PMS', 'AGO'], required=False, allow_blank=True)


class DepositInput(serializers.Serializer):
    idempotency_key = serializers.UUIDField()
    deposit_date = BusinessDateField()
    amount = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal('0.01'))
    bank_account = serializers.CharField(max_length=200, required=False, allow_blank=True, default='')
    reference = serializers.CharField(max_length=200, required=False, allow_blank=True, default='')
    notes = serializers.CharField(required=False, allow_blank=True, default='')
    allocations = AllocationInput(many=True, required=False, default=list)
    supersedes = serializers.IntegerField(required=False, min_value=1)
    reason = serializers.CharField(required=False, allow_blank=False, trim_whitespace=True)
    voided = serializers.BooleanField(required=False, default=False)

    def validate(self, data):
        if sum((a['amount'] for a in data['allocations']), Decimal('0')) > data['amount']:
            raise serializers.ValidationError({'allocations': 'Allocations cannot exceed the deposit amount.'})
        if data.get('supersedes') and not data.get('reason'):
            raise serializers.ValidationError({'reason': 'A correction reason is required.'})
        if not data.get('supersedes') and data.get('reason'):
            raise serializers.ValidationError({'reason': 'A reason is only accepted for a correction.'})
        if data['voided'] and (not data.get('supersedes') or data['allocations']):
            raise serializers.ValidationError({'voided': 'A void requires a correction and no allocations.'})
        return data


def detail(row):
    evidence = []
    source = row
    while source:
        evidence.extend({'id': e.id, 'deposit': source.id, 'sha256': e.sha256} for e in source.evidence.all().order_by('id'))
        source = source.supersedes
    return {'id': row.id, 'idempotency_key': str(row.key), 'deposit_date': row.deposit_date,
            'amount': str(row.amount), 'bank_account': row.bank_account, 'reference': row.reference,
            'notes': row.notes, 'recorded_by': row.created_by_id, 'recorded_at': row.created_at,
            'supersedes': row.supersedes_id, 'proposed_replacement_for': row.proposed_replacement_for_id,
            'awaiting_review': bool(row.proposed_replacement_for_id and not row.published_at),
            'published_by': row.published_by_id, 'published_at': row.published_at, 'reason': row.reason, 'current': row.current, 'voided': row.voided, 'evidence': evidence,
            'allocations': [{'id': a.id, 'trading_date': a.trading_date, 'amount': str(a.amount),
                             'product_type': a.product_type or None} for a in row.allocations.all()]}


class BankDepositView(APIView):
    permission_classes = [IsAuthenticated]
    approve_proposal = False

    def get(self, request, deposit_id=None):
        station = station_for(request.user, request=request, review=True)
        rows = BankDeposit.objects.filter(station=station).prefetch_related('allocations').order_by('-id')
        if deposit_id is not None:
            row = rows.filter(pk=deposit_id).first()
            if not row: raise Http404
            return Response(detail(row))
        if request.query_params.get('history') != 'true': rows = rows.filter(current=True)
        return Response([detail(row) for row in rows])

    def post(self, request, deposit_id=None):
        station = station_for(request.user, request=request, review=self.approve_proposal)
        if self.approve_proposal:
            return self.publish(request, station, deposit_id)
        if deposit_id is not None:
            raise Http404
        serializer = DepositInput(data=request.data); serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        fingerprint_data = dict(data)
        if not fingerprint_data['voided']:
            fingerprint_data.pop('voided')  # Preserve keys recorded before void support.
        fingerprint = hashlib.sha256(json.dumps(fingerprint_data, sort_keys=True, default=str, separators=(',', ':')).encode()).hexdigest()
        with transaction.atomic():
            station = lock_authorized_station(request, station)
            existing = BankDeposit.objects.filter(station=station, key=data['idempotency_key']).first()
            if existing:
                if existing.created_by_id != request.user.id or existing.fingerprint != fingerprint:
                    raise serializers.ValidationError({'idempotency_key': 'Key belongs to a different request or actor.'})
                return Response({**detail(existing), 'replayed': True})
            require_open(station, data['deposit_date'])
            for allocation in data['allocations']:
                require_open(station, allocation['trading_date'])
            old = None
            proposal = bool(station.operational_cutover and data.get('supersedes') and
                            not can_publish_corrections(request.user, station))
            if data.get('supersedes'):
                old = BankDeposit.objects.filter(station=station, pk=data['supersedes'], current=True).first()
                if not old: raise serializers.ValidationError({'supersedes': 'Current station deposit not found; refresh before correcting.'})
                require_open(station, old.deposit_date)
                for allocation in old.allocations.all():
                    require_open(station, allocation.trading_date)
                if data['voided'] and old.amount != data['amount']:
                    raise serializers.ValidationError({'amount': 'A void must retain the previous recorded amount.'})
                if not proposal:
                    old.current = False
                    old.save(update_fields=['current'])
            if data['reference'] and BankDeposit.objects.filter(
                station=station, current=True, bank_account=data['bank_account'], reference=data['reference'],
            ).exclude(pk=old.pk if old else None).exists():
                raise serializers.ValidationError({'reference': 'This bank account and reference are already recorded for the station.'})
            row = BankDeposit.objects.create(station=station, key=data['idempotency_key'], fingerprint=fingerprint,
                deposit_date=data['deposit_date'], amount=data['amount'], bank_account=data['bank_account'],
                reference=data['reference'], notes=data['notes'], created_by=request.user,
                supersedes=old if not proposal else None, proposed_replacement_for=old if proposal else None,
                current=not proposal, reason=data.get('reason', ''), voided=data['voided'])
            BankAllocation.objects.bulk_create([BankAllocation(deposit=row, **a) for a in data['allocations']])
            from ..services.alerts import schedule_refresh
            affected = {a['trading_date'] for a in data['allocations']}
            if old: affected.update(old.allocations.values_list('trading_date', flat=True))
            if not proposal:
                for day in affected:
                    schedule_refresh(station.id, day)
        return Response({**detail(row), 'replayed': False}, status=201)

    def publish(self, request, station, deposit_id):
        from django.utils import timezone
        from ..services.alerts import schedule_refresh

        with transaction.atomic():
            station = lock_authorized_station(request, station, review=True)
            if not station.operational_cutover or not can_publish_corrections(request.user, station):
                raise Http404
            row = BankDeposit.objects.filter(pk=deposit_id, station=station, proposed_replacement_for__isnull=False).first()
            if not row:
                raise Http404
            if row.published_at:
                return Response(detail(row))
            previous = row.proposed_replacement_for
            if not previous.current:
                raise serializers.ValidationError({'supersedes': 'The reported deposit changed. Submit a new proposal.'})
            for record in (previous, row):
                require_open(station, record.deposit_date)
                for allocation in record.allocations.all():
                    require_open(station, allocation.trading_date)
            if row.reference and BankDeposit.objects.filter(
                station=station, current=True, bank_account=row.bank_account, reference=row.reference,
            ).exclude(pk=previous.pk).exists():
                raise serializers.ValidationError({'reference': 'This reference is already recorded for the station.'})
            previous.current = False
            previous.save(update_fields=['current'])
            row.current = True
            row.supersedes = previous
            row.published_by = request.user
            row.published_at = timezone.now()
            row.save(update_fields=['current', 'supersedes', 'published_by', 'published_at'])
            dates = BankAllocation.objects.filter(deposit__in=[previous, row]).values_list('trading_date', flat=True).distinct()
            for day in dates:
                schedule_refresh(station.id, day)
        return Response(detail(row))


class CalendarInput(serializers.Serializer):
    effective_from = BusinessDateField()
    working_weekdays = serializers.ListField(child=serializers.IntegerField(min_value=0, max_value=6), allow_empty=False)
    excluded_dates = serializers.ListField(child=BusinessDateField(), required=False, default=list)
    expected_revision = serializers.IntegerField(required=False, min_value=1)
    reason = serializers.CharField(allow_blank=False, trim_whitespace=True)

    def validate_working_weekdays(self, value):
        if len(value) != len(set(value)): raise serializers.ValidationError('Weekdays must be unique.')
        return sorted(value)


class BankingCalendarView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from ..models import BankingCalendar
        station = station_for(request.user, request=request)
        if station.operational_cutover:
            raise Http404
        return Response([{'id': row.id, 'effective_from': row.effective_from, 'working_weekdays': row.working_weekdays,
                          'excluded_dates': row.excluded_dates, 'reason': row.reason, 'actor': row.created_by_id,
                          'recorded_at': row.created_at} for row in BankingCalendar.objects.filter(station=station).order_by('-effective_from', '-id')])

    def post(self, request):
        from ..models import BankingCalendar
        station = station_for(request.user, request=request, write=True)
        if station.operational_cutover:
            raise Http404
        inp = CalendarInput(data=request.data); inp.is_valid(raise_exception=True)
        data = inp.validated_data
        with transaction.atomic():
            station = lock_authorized_station(request, station)
            if station.operational_cutover:
                raise Http404
            previous = BankingCalendar.objects.filter(station=station, effective_from=data['effective_from']).order_by('-id').first()
            dates = sorted({d.isoformat() for d in data['excluded_dates']})
            if previous and previous.working_weekdays == data['working_weekdays'] and previous.excluded_dates == dates and previous.created_by_id == request.user.id and previous.reason == data['reason']:
                return Response({'id': previous.id, 'replayed': True})
            require_open(station, data['effective_from'], onward=True)
            if previous and data.get('expected_revision') != previous.id:
                raise serializers.ValidationError({'expected_revision': 'Supply the latest same-date calendar revision.'})
            if not previous and data.get('expected_revision'):
                raise serializers.ValidationError({'expected_revision': 'No calendar revision exists for this date.'})
            row = BankingCalendar.objects.create(station=station, effective_from=data['effective_from'],
                    working_weekdays=data['working_weekdays'], excluded_dates=dates,
                    reason=data['reason'], created_by=request.user)
        return Response({'id': row.id, 'replayed': False}, status=201)


def reconciliation(station, day):
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    from django.db.models import Sum
    from django.utils import timezone
    from ..models import FinancialCalculation, BankingCalendar, BankDeposit, PhysicalCalculation
    from ..services.stages import official_revisions
    financial = FinancialCalculation.objects.filter(station=station, trading_date=day, current=True).first()
    if financial:
        official = {r.stage: r for r in official_revisions(station, include_unreviewed=True).filter(day__trading_date=day)}
        op, fin = official.get('operational'), official.get('financial')
        physical = PhysicalCalculation.objects.filter(station=station, trading_date=day, current=True, revision=op).first() if op else None
        if (not fin or fin.needs_equipment_review or fin.needs_legacy_review
                or (op and (op.needs_equipment_review or op.needs_legacy_review))
                or financial.financial_revision_id != fin.id
                or financial.operational_revision_id != (op.id if op else None)
                or financial.physical_calculation_id != (physical.id if physical else None)):
            financial = None
    amount = financial.payload.get('cash', {}).get('expected_bank_deposit') if financial else None
    expected = Decimal(str(amount)) if amount is not None else None
    remaining = financial.payload.get('cash', {}).get('expected_remaining_cash') if financial else None
    negative = any(value is not None and Decimal(str(value)) < 0 for value in (amount, remaining))
    allocations = BankAllocation.objects.filter(deposit__station=station, deposit__current=True, deposit__voided=False, trading_date=day)
    allocated = allocations.aggregate(total=Sum('amount'))['total'] or Decimal('0')
    evidence_ids = set()
    for deposit in BankDeposit.objects.filter(pk__in=allocations.values('deposit_id')):
        while deposit:
            evidence_ids.update(deposit.evidence.values_list('id', flat=True))
            deposit = deposit.supersedes
    calendar = BankingCalendar.objects.filter(station=station, effective_from__lte=day).order_by('-effective_from', '-id').first()
    weekdays = calendar.working_weekdays if calendar else [0, 1, 2, 3, 4]
    exclusions = set(calendar.excluded_dates if calendar else [])
    due = day + timedelta(days=1)
    while due.weekday() not in weekdays or due.isoformat() in exclusions: due += timedelta(days=1)
    difference = expected - allocated if expected is not None and expected >= 0 else None
    if difference is None: status = 'unavailable'
    elif difference <= 0: status = 'deposited'
    elif timezone.localtime(timezone.now(), ZoneInfo('Africa/Lagos')).date() > due: status = 'overdue'
    elif allocated: status = 'partially_deposited'
    else: status = 'pending'
    observation = {'trading_date': day.isoformat(), 'financial_calculation': financial.id if financial else None,
                   'expected_deposit': str(expected) if expected is not None else None, 'allocated_deposits': str(allocated),
                   'allocation_ids': list(allocations.order_by('id').values_list('id', flat=True)), 'evidence_ids': sorted(evidence_ids),
                   'calendar_id': calendar.id if calendar else None, 'due_date': due.isoformat()}
    return {**observation, 'outstanding': str(max(difference, Decimal('0'))) if difference is not None else None,
            'excess': str(max(-difference, Decimal('0'))) if difference is not None else None,
            'discrepancy': str(difference) if difference is not None else None,
            'calendar': 'configured' if calendar else 'provisional_monday_friday', 'status': status,
            'reason': 'Negative expected deposit requires review.' if negative else ('Current expected deposit is unavailable.' if expected is None else '')}, observation


def observation_fingerprint(observation):
    return hashlib.sha256(json.dumps(observation, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


class BankReconciliationView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, trading_date):
        from ..models import BankVerification, BankReconciliationResult, BankDepositEvidence
        from .stages import verify_stored_evidence
        station = station_for(request.user, request=request)
        if station.operational_cutover:
            raise Http404
        day = query_date(trading_date)
        result, observation = reconciliation(station, day)
        fingerprint = observation_fingerprint(observation)
        if request.query_params.get('history') == 'true':
            return Response([{'id': item.id, 'trading_date': item.trading_date, 'actor': item.actor_id,
                              'calculated_at': item.calculated_at, 'current': item.fingerprint == fingerprint,
                              'result': item.payload}
                             for item in BankReconciliationResult.objects.filter(station=station, trading_date=day).order_by('-id')])
        verification = BankVerification.objects.filter(station=station, trading_date=day, fingerprint=observation_fingerprint(observation)).order_by('-id').first()
        if verification:
            for evidence in BankDepositEvidence.objects.filter(pk__in=observation['evidence_ids'], deposit__station=station):
                verify_stored_evidence(evidence)
        result['verification'] = {'id': verification.id, 'actor': verification.actor_id, 'recorded_at': verification.recorded_at, 'reason': verification.reason} if verification else None
        saved = BankReconciliationResult.objects.filter(station=station, trading_date=day, fingerprint=fingerprint).first()
        result['result_version'] = saved.id if saved else None
        result['observation_version'] = fingerprint
        return Response(result)

    def post(self, request, trading_date):
        from ..models import BankReconciliationResult
        station = station_for(request.user, request=request)
        if station.operational_cutover:
            raise Http404
        day = query_date(trading_date)
        with transaction.atomic():
            station = lock_authorized_station(request, station)
            if station.operational_cutover:
                raise Http404
            require_open(station, day)
            result, observation = reconciliation(station, day)
            fingerprint = observation_fingerprint(observation)
            row, created = BankReconciliationResult.objects.get_or_create(station=station, trading_date=day, fingerprint=fingerprint,
                defaults={'actor': request.user, 'payload': result})
        return Response({'id': row.id, 'created': created, 'calculated_at': row.calculated_at, 'result': row.payload}, status=201 if created else 200)


class BankVerificationView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, trading_date):
        from ..models import BankVerification, BankDepositEvidence
        from .stages import verify_stored_evidence
        station = station_for(request.user, request=request, write=True)
        if station.operational_cutover:
            raise Http404
        day = query_date(trading_date)
        class Input(serializers.Serializer):
            reason = serializers.CharField(allow_blank=False, trim_whitespace=True)
            observation_version = serializers.RegexField(r'^[0-9a-f]{64}$')
        inp = Input(data=request.data); inp.is_valid(raise_exception=True)
        with transaction.atomic():
            station = lock_authorized_station(request, station, write=True)
            if station.operational_cutover:
                raise Http404
            require_open(station, day)
            result, observation = reconciliation(station, day)
            fingerprint = observation_fingerprint(observation)
            if inp.validated_data['observation_version'] != fingerprint:
                return Response({'detail': 'Bank reconciliation inputs changed. Refresh and review again.'},
                                status=409)
            if result['status'] == 'unavailable':
                raise serializers.ValidationError({'detail': 'Incomplete reconciliation cannot be verified.'})
            for evidence in BankDepositEvidence.objects.filter(pk__in=observation['evidence_ids'], deposit__station=station):
                verify_stored_evidence(evidence)
            existing = BankVerification.objects.filter(station=station, trading_date=day, fingerprint=fingerprint, actor=request.user).first()
            if existing:
                if existing.reason != inp.validated_data['reason']:
                    raise serializers.ValidationError({'reason': 'This observation was already verified with a different reason.'})
                return Response({'id': existing.id, 'replayed': True})
            row = BankVerification.objects.create(station=station, trading_date=day, fingerprint=fingerprint,
                    observation=observation, reason=inp.validated_data['reason'], actor=request.user)
        return Response({'id': row.id, 'replayed': False}, status=201)


class BankObligationsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from datetime import timedelta
        station = station_for(request.user, request=request)
        if station.operational_cutover:
            raise Http404
        start, end = query_date(request.query_params.get('start')), query_date(request.query_params.get('end'))
        if start > end or (end - start).days > 366:
            raise serializers.ValidationError({'end': 'Specify a range of at most 367 days.'})
        try: page = int(request.query_params.get('page', '1'))
        except ValueError: raise serializers.ValidationError({'page': 'Use a positive page number.'})
        if page < 1: raise serializers.ValidationError({'page': 'Use a positive page number.'})
        status = request.query_params.get('status')
        if status and status not in ('pending', 'partially_deposited', 'deposited', 'overdue', 'unavailable'):
            raise serializers.ValidationError({'status': 'Invalid reconciliation status.'})
        count = (end - start).days + 1
        first = 31 * (page - 1)
        rows = []
        for offset in range(first, min(count, first + 31)):
            day = start + timedelta(days=offset)
            result, _ = reconciliation(station, day)
            if not status or result['status'] == status: rows.append(result)
        return Response({'start': start, 'end': end, 'page': page, 'page_size': 31,
                         'date_count': count, 'results': rows})
