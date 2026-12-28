import hashlib
import tempfile
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from daily_ops.models import (FinancialAmbiguityResolution, FinancialCalculation, StageEvidence, StageFinancialFact, StageRevision)
from daily_ops.tests import test_financial_reconciliation
from daily_ops.tests.answers import answer


class FinancialSubmissionIntegrityTests(TestCase):
    setUp=test_financial_reconciliation.FinancialReconciliationTests.setUp
    prepare=test_financial_reconciliation.FinancialReconciliationTests.prepare
    resolution='/api/trading-days/2026-01-01/financial-ambiguity-resolutions/'
    calc='/api/trading-days/2026-01-01/financial-reconciliation/'

    def payload(self, revision, fact, decision='independent'):
        return {'expected_revision':revision.id,'idempotency_key':str(uuid4()),'reason':'Owner checked historical records',
                'decisions':[{'fact_id':fact.id,'decision':decision,'reason':'Verified source'}]}

    def test_missing_and_corrupt_inherited_evidence_block_resolution_atomically(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            fin=self.prepare(); fact=StageFinancialFact.objects.create(revision=fin,classification='expense',amount=10,product_type='PMS',payment_method='cash',lineage_ambiguous=True)
            content=b'required evidence'; evidence=StageEvidence.objects.create(revision=fin,financial_fact=fact,file=SimpleUploadedFile('receipt.pdf',content),uploaded_by=self.user,request_key=uuid4(),sha256=hashlib.sha256(content).hexdigest())
            original_name=evidence.file.name; payload=self.payload(fin,fact)
            evidence.file.storage.delete(original_name)
            missing=self.client.post(self.resolution,payload,format='json')
            self.assertEqual(missing.status_code,409,missing.data)
            self.assertEqual(StageRevision.objects.filter(day=self.day,stage='financial',status='submitted').count(),1)
            self.assertFalse(FinancialAmbiguityResolution.objects.exists())
            self.assertEqual(StageEvidence.objects.get(pk=evidence.id).financial_fact_id,fact.id)
            with evidence.file.storage.open(original_name,'wb') as stream: stream.write(b'corrupt')
            corrupt=self.client.post(self.resolution,payload,format='json')
            self.assertEqual(corrupt.status_code,409,corrupt.data)
            self.assertFalse(FinancialAmbiguityResolution.objects.exists())
            with evidence.file.storage.open(original_name,'wb') as stream: stream.write(content)
            good=self.client.post(self.resolution,payload,format='json')
            self.assertEqual(good.status_code,201,good.data)
            self.assertEqual(StageEvidence.objects.get(pk=evidence.id).financial_fact_id,fact.id)

    def test_excluded_actual_cash_keeps_independent_values_and_cannot_satisfy_new_submission(self):
        fin=self.prepare(); actual=fin.financial_facts.get(classification='actual_remaining_cash')
        actual.lineage_ambiguous=True; actual.save(update_fields=['lineage_ambiguous'])
        result=self.client.post(self.resolution,self.payload(fin,actual,'superseded'),format='json')
        self.assertEqual(result.status_code,201,result.data)
        data=self.client.get(self.calc).data
        self.assertEqual(data['status'],'partial')
        self.assertEqual(Decimal(data['cash']['gross_cash_sales']),800000)
        self.assertEqual(Decimal(data['station']['accounted_revenue']),800000)
        self.assertEqual(Decimal(data['station']['operating_expenses']),18500)
        self.assertEqual(Decimal(data['station']['expected_net_profit']),70195)
        self.assertEqual(Decimal(data['cash']['expected_bank_deposit']),781500)
        self.assertIsNone(data['cash']['actual_remaining_cash']); self.assertIsNone(data['cash']['cash_discrepancy'])
        draft=self.client.post('/api/trading-days/2026-01-01/financial/draft/',{'expected_official_revision':result.data['revision'],'reason':'Finish correction'},format='json').data
        draft=answer(self.client,draft)
        rejected=self.client.post(f'/api/stage-revisions/{draft["id"]}/submit/',{'expected_version':draft['version']},format='json')
        self.assertEqual(rejected.status_code,400,rejected.data)
        self.assertEqual(StageRevision.objects.get(pk=draft['id']).status,'draft')
        # Explicitly recorded zero is an effective value, unlike missing cash.
        rows=[{'id':f['id'],'amount':f['amount']} for f in draft['financial_facts']]+[{'classification':'actual_remaining_cash','amount':'0'}]
        updated=self.client.patch(f'/api/stage-revisions/{draft["id"]}/',{'expected_version':draft['version'],'financial_facts':rows},format='json')
        self.assertEqual(updated.status_code,200,updated.data)
        self.assertEqual(self.client.post(f'/api/stage-revisions/{draft["id"]}/submit/',{'expected_version':updated.data['version']},format='json').status_code,200)
        cash=self.client.post(self.calc).data['cash']
        self.assertEqual(Decimal(cash['actual_remaining_cash']),0)
        self.assertEqual(Decimal(cash['cash_discrepancy']),781500)

    def test_normal_calculation_retry_attaches_only_exact_resolution_revision(self):
        fin=self.prepare(); fact=StageFinancialFact.objects.create(revision=fin,classification='expense',amount=7,product_type='PMS',payment_method='cash',lineage_ambiguous=True)
        before=self.client.post(self.calc).data; payload=self.payload(fin,fact)
        with patch('daily_ops.api.financial_resolution.calculate_day',side_effect=RuntimeError('temporary')):
            saved=self.client.post(self.resolution,payload,format='json')
        self.assertEqual(saved.status_code,201,saved.data); self.assertEqual(saved.data['calculation']['status'],'unavailable')
        event=FinancialAmbiguityResolution.objects.get(pk=saved.data['id']); self.assertIsNone(event.result_calculation_id)
        self.assertEqual(event.previous_calculation_id,before['id'])
        self.assertTrue(StageFinancialFact.objects.get(pk=fact.id).lineage_ambiguous)
        retried=self.client.post(self.calc); self.assertEqual(retried.status_code,201,retried.data)
        event.refresh_from_db(); self.assertEqual(event.result_calculation_id,retried.data['id'])
        self.assertEqual(event.result_calculation.financial_revision_id,event.revision_id)
        history=self.client.get(self.resolution,{'history':'true'}).data
        self.assertEqual(history[0]['financial_impact']['after']['id'],retried.data['id'])
        # A later correction and calculation cannot replace the recorded impact.
        draft=self.client.post('/api/trading-days/2026-01-01/financial/draft/',{'expected_official_revision':event.revision_id,'reason':'Later correction'},format='json').data
        draft=answer(self.client,draft)
        self.assertEqual(self.client.post(f'/api/stage-revisions/{draft["id"]}/submit/',{'expected_version':draft['version']},format='json').status_code,200)
        later=self.client.post(self.calc); self.assertEqual(later.status_code,200)  # Calculated by the submission.
        event.refresh_from_db(); self.assertEqual(event.result_calculation_id,retried.data['id'])
        self.assertNotEqual(later.data['id'],event.result_calculation_id)
