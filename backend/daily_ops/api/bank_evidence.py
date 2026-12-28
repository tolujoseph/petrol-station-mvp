"""Private immutable supporting evidence for bank deposit versions."""
import hashlib
import logging
import uuid
from django.db import transaction
from django.http import FileResponse, Http404
from rest_framework import serializers
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..models import BankDeposit, BankDepositEvidence, BankEvidenceRecovery, User
from .foundation import lock_authorized_station, station_for
from .stages import EvidenceConflict, EvidenceMissing, EvidenceStorageUnavailable, verify_evidence_file, verify_stored_evidence

logger = logging.getLogger(__name__)
MAX_BYTES = 10 * 1024 * 1024


def uploaded_file(request):
    item = request.FILES.get('file')
    if item is None or item.size == 0 or item.size > MAX_BYTES:
        raise serializers.ValidationError({'file': 'Provide a nonempty file of at most 10 MiB.'})
    head = item.read(8); item.seek(0)
    if not (head.startswith(b'%PDF-') or head.startswith(b'\x89PNG\r\n\x1a\n') or head.startswith(b'\xff\xd8\xff')):
        raise serializers.ValidationError({'file': 'Only PDF, PNG and JPEG evidence is accepted.'})
    digest = hashlib.sha256()
    for chunk in item.chunks(): digest.update(chunk)
    item.seek(0)
    return item, digest.hexdigest()


def delete_best_effort(storage, name):
    if name:
        try: storage.delete(name)
        except Exception: logger.exception('Could not clean up unrecorded bank evidence object')


class BankEvidenceUploadView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, deposit_id):
        station = station_for(request.user, request=request)
        try: key = uuid.UUID(request.data.get('idempotency_key', ''))
        except (TypeError, ValueError, AttributeError): raise serializers.ValidationError({'idempotency_key': 'Provide a UUID.'})
        item, digest = uploaded_file(request)
        saved_name = None; storage = None
        try:
            with transaction.atomic():
                lock_authorized_station(request, station)
                deposit = BankDeposit.objects.filter(pk=deposit_id, station=station).first()
                if not deposit or (request.user.role != User.Role.OWNER and deposit.created_by_id != request.user.id): raise Http404
                existing = deposit.evidence.filter(request_key=key).first()
                if existing:
                    if existing.sha256 != digest or existing.uploaded_by_id != request.user.id:
                        raise serializers.ValidationError({'idempotency_key': 'Key belongs to different evidence or actor.'})
                    verify_stored_evidence(existing)
                    return Response({'id': existing.id, 'replayed': True})
                if not deposit.current and not (deposit.proposed_replacement_for_id and not deposit.published_at):
                    raise Http404
                from ..services.month_closure import require_open
                require_open(station, deposit.deposit_date)
                for allocation in deposit.allocations.all():
                    require_open(station, allocation.trading_date)
                evidence = BankDepositEvidence(deposit=deposit, uploaded_by=request.user, request_key=key, sha256=digest)
                storage = evidence.file.storage
                try: evidence.file.save(uuid.uuid4().hex, item, save=False)
                except Exception:
                    logger.exception('Bank evidence upload failed')
                    raise EvidenceStorageUnavailable()
                saved_name = evidence.file.name
                try:
                    if not verify_evidence_file(storage, saved_name, digest, None): raise EvidenceStorageUnavailable()
                except EvidenceConflict: raise EvidenceStorageUnavailable('Upload verification failed; retry later.')
                evidence.save()
        except Exception:
            if storage: delete_best_effort(storage, saved_name)
            raise
        return Response({'id': evidence.id, 'replayed': False}, status=201)


class BankEvidenceDownloadView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, evidence_id):
        station = station_for(request.user, request=request, review=True)
        evidence = BankDepositEvidence.objects.filter(pk=evidence_id, deposit__station=station).first()
        if not evidence: raise Http404
        name = verify_stored_evidence(evidence)
        try: stream = evidence.file.storage.open(name, 'rb')
        except FileNotFoundError: raise EvidenceMissing()
        except Exception: raise EvidenceStorageUnavailable()
        response = FileResponse(stream, as_attachment=True, filename='bank-evidence')
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response


class BankEvidenceRecoveryView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def get(self, request, evidence_id):
        station = station_for(request.user, request=request)
        evidence = BankDepositEvidence.objects.filter(pk=evidence_id, deposit__station=station).first()
        if not evidence: raise Http404
        return Response(list(evidence.recoveries.order_by('id').values('id', 'actor_id', 'recorded_at', 'action')))

    def post(self, request, evidence_id):
        station = station_for(request.user, request=request)
        item, digest = uploaded_file(request)
        saved_name = None; storage = None
        try:
            with transaction.atomic():
                lock_authorized_station(request, station)
                evidence = BankDepositEvidence.objects.filter(pk=evidence_id, deposit__station=station).first()
                if not evidence or (request.user.role != User.Role.OWNER and evidence.uploaded_by_id != request.user.id): raise Http404
                if digest != evidence.sha256: raise EvidenceConflict('The supplied file does not match the original evidence hash.')
                try:
                    verify_stored_evidence(evidence)
                    return Response({'id': evidence.id, 'recovered': False})
                except (EvidenceMissing, EvidenceConflict): pass
                storage = evidence.file.storage
                try: saved_name = storage.save(f'bank_evidence_recovery/{evidence.id}/{uuid.uuid4().hex}', item)
                except Exception:
                    logger.exception('Bank evidence recovery write failed')
                    raise EvidenceStorageUnavailable()
                try:
                    if not verify_evidence_file(storage, saved_name, evidence.sha256, evidence.pk): raise EvidenceStorageUnavailable()
                except EvidenceConflict: raise EvidenceStorageUnavailable('Recovery verification failed; retry later.')
                event = BankEvidenceRecovery.objects.create(evidence=evidence, actor=request.user, action='restored', storage_name=saved_name)
        except Exception:
            if storage: delete_best_effort(storage, saved_name)
            raise
        return Response({'id': evidence.id, 'recovered': True, 'audit_id': event.id}, status=201)
