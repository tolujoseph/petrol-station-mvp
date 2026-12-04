import tempfile
from unittest.mock import patch
from uuid import uuid4
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from daily_ops.models import BankDepositEvidence, BankEvidenceRecovery, Station, User
from daily_ops.tests import test_financial_reconciliation


class BankEvidenceTests(TestCase):
    setUp = test_financial_reconciliation.FinancialReconciliationTests.setUp

    def setUp(self):
        test_financial_reconciliation.FinancialReconciliationTests.setUp(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = override_settings(MEDIA_ROOT=self.tmp.name); self.settings.enable()
        self.addCleanup(self.tmp.cleanup); self.addCleanup(self.settings.disable)
        data={'idempotency_key':str(uuid4()),'deposit_date':'2026-01-02','amount':'100','allocations':[{'trading_date':'2026-01-01','amount':'100'}]}
        self.deposit=self.client.post('/api/station/bank-deposits/',data,format='json').data['id']
        self.upload=f'/api/station/bank-deposits/{self.deposit}/evidence/'
        self.key=str(uuid4()); self.original=b'%PDF-1.4\noriginal document'

    def file(self, content=None):
        return SimpleUploadedFile('receipt.pdf', content if content is not None else self.original, content_type='application/pdf')

    def test_upload_replay_corruption_recovery_and_cross_station(self):
        first=self.client.post(self.upload,{'idempotency_key':self.key,'file':self.file()},format='multipart')
        self.assertEqual(first.status_code,201,first.data)
        evidence=BankDepositEvidence.objects.get(pk=first.data['id'])
        original_name=evidence.file.name; original_hash=evidence.sha256
        self.assertEqual(self.client.post(self.upload,{'idempotency_key':self.key,'file':self.file()},format='multipart').status_code,200)
        with evidence.file.storage.open(original_name,'wb') as f: f.write(b'corrupt')
        self.assertEqual(self.client.post(self.upload,{'idempotency_key':self.key,'file':self.file()},format='multipart').status_code,409)
        download=f'/api/station/bank-evidence/{evidence.id}/'
        recovery=download+'recover/'
        self.assertEqual(self.client.get(download).status_code,409)
        self.assertEqual(self.client.post(recovery,{'file':self.file(b'%PDF-wrong')},format='multipart').status_code,409)
        other=Station.objects.create(name='Foreign')
        user=User.objects.create_user(username='foreign-bank-evidence',station=other,role='owner')
        self.client.force_authenticate(user)
        self.assertEqual(self.client.post(recovery,{'file':self.file()},format='multipart').status_code,404)
        self.client.force_authenticate(self.user)
        fixed=self.client.post(recovery,{'file':self.file()},format='multipart')
        self.assertEqual(fixed.status_code,201,fixed.data)
        self.assertEqual(b''.join(self.client.get(download).streaming_content),self.original)
        self.assertEqual(self.client.post(self.upload,{'idempotency_key':self.key,'file':self.file()},format='multipart').status_code,200)
        self.assertFalse(self.client.post(recovery,{'file':self.file()},format='multipart').data['recovered'])
        self.assertEqual(BankEvidenceRecovery.objects.count(),1)
        evidence.refresh_from_db(); self.assertEqual(evidence.file.name,original_name); self.assertEqual(evidence.sha256,original_hash)
        with evidence.file.storage.open(original_name,'rb') as f: self.assertEqual(f.read(),b'corrupt')

    def test_storage_failures_and_retries(self):
        with patch('django.core.files.storage.filesystem.FileSystemStorage._save',side_effect=OSError('offline')):
            self.assertEqual(self.client.post(self.upload,{'idempotency_key':self.key,'file':self.file()},format='multipart').status_code,503)
        self.assertFalse(BankDepositEvidence.objects.exists())
        first=self.client.post(self.upload,{'idempotency_key':self.key,'file':self.file()},format='multipart')
        self.assertEqual(first.status_code,201)
        evidence=BankDepositEvidence.objects.get(pk=first.data['id'])
        with patch.object(evidence.file.storage,'exists',side_effect=OSError('offline')):
            self.assertEqual(self.client.get(f'/api/station/bank-evidence/{evidence.id}/').status_code,503)
        self.assertEqual(self.client.get(f'/api/station/bank-evidence/{evidence.id}/').status_code,200)

    def test_verification_checks_evidence_and_later_corruption(self):
        test_financial_reconciliation.FinancialReconciliationTests.prepare(self)
        self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/')
        created=self.client.post(self.upload,{'idempotency_key':self.key,'file':self.file()},format='multipart')
        evidence=BankDepositEvidence.objects.get(pk=created.data['id'])
        endpoint='/api/trading-days/2026-01-01/bank-reconciliation/'
        verification = {'reason': 'Reviewed',
                        'observation_version': self.client.get(endpoint).data['observation_version']}
        with evidence.file.storage.open(evidence.file.name,'wb') as f: f.write(b'broken')
        self.assertEqual(self.client.post(endpoint+'verify/', verification, format='json').status_code,409)
        self.assertEqual(self.client.post(f'/api/station/bank-evidence/{evidence.id}/recover/',{'file':self.file()},format='multipart').status_code,201)
        self.assertEqual(self.client.post(endpoint+'verify/', verification, format='json').status_code,201)
        self.assertIsNotNone(self.client.get(endpoint).data['verification'])
        recovery=evidence.recoveries.get()
        with evidence.file.storage.open(recovery.storage_name,'wb') as f: f.write(b'broken again')
        self.assertEqual(self.client.get(endpoint).status_code,409)
        self.assertEqual(self.client.post(f'/api/station/bank-evidence/{evidence.id}/recover/',{'file':self.file()},format='multipart').status_code,201)
        self.assertIsNotNone(self.client.get(endpoint).data['verification'])

    def test_correction_preserves_evidence_and_failed_recovery_retries(self):
        uploaded=self.client.post(self.upload,{'idempotency_key':self.key,'file':self.file()},format='multipart')
        evidence=BankDepositEvidence.objects.get(pk=uploaded.data['id'])
        correction={'idempotency_key':str(uuid4()), 'deposit_date':'2026-01-02', 'amount':'100',
                    'supersedes':self.deposit, 'reason':'Correct bank name', 'bank_account':'Main',
                    'allocations':[{'trading_date':'2026-01-01','amount':'100'}]}
        new=self.client.post('/api/station/bank-deposits/',correction,format='json')
        self.assertEqual(new.status_code,201,new.data)
        self.assertEqual(new.data['evidence'][0]['deposit'],self.deposit)
        evidence.file.storage.delete(evidence.file.name)
        endpoint=f'/api/station/bank-evidence/{evidence.id}/recover/'
        with patch('django.core.files.storage.filesystem.FileSystemStorage._save',side_effect=OSError('offline')):
            self.assertEqual(self.client.post(endpoint,{'file':self.file()},format='multipart').status_code,503)
        self.assertFalse(BankEvidenceRecovery.objects.exists())
        self.assertEqual(self.client.post(endpoint,{'file':self.file()},format='multipart').status_code,201)
        self.assertEqual(b''.join(self.client.get(f'/api/station/bank-evidence/{evidence.id}/').streaming_content),self.original)
