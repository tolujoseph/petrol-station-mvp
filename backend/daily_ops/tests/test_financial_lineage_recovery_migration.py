import hashlib
import tempfile
import uuid
from decimal import Decimal
from unittest.mock import patch
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from daily_ops.models import User, StageEvidence, StageFinancialFact, FinancialLineageRecovery
from daily_ops.tests.answers import answer


class MigratedFinancialLineageRecoveryTests(TransactionTestCase):
    def setUp(self):
        self.media=tempfile.TemporaryDirectory()
        self.override=override_settings(MEDIA_ROOT=self.media.name); self.override.enable()
        self.addCleanup(self.override.disable); self.addCleanup(self.media.cleanup)

    def tearDown(self):
        ex=MigrationExecutor(connection); ex.migrate(ex.loader.graph.leaf_nodes()); super().tearDown()

    def test_pre_0038_mixed_same_classification_with_evidence_recovers_through_0039(self):
        old=[('daily_ops','0037_invalidate_financial_coverage_results')]
        through=[('daily_ops','0039_financialcorrectionreview')]
        latest=MigrationExecutor(connection).loader.graph.leaf_nodes()
        ex=MigrationExecutor(connection); ex.migrate(old); apps=ex.loader.project_state(old).apps
        Station=apps.get_model('daily_ops','Station'); OldUser=apps.get_model('daily_ops','User')
        Day=apps.get_model('daily_ops','TradingDay'); Rev=apps.get_model('daily_ops','StageRevision')
        Fact=apps.get_model('daily_ops','StageFinancialFact'); Evidence=apps.get_model('daily_ops','StageEvidence')
        station=Station.objects.create(name='Station A'); foreign_station=Station.objects.create(name='Station B')
        manager=OldUser.objects.create(username='migration-manager',station_id=station.id,role='manager')
        other=OldUser.objects.create(username='other-manager',station_id=station.id,role='manager')
        foreign=OldUser.objects.create(username='foreign-manager',station_id=foreign_station.id,role='manager')
        day=Day.objects.create(station_id=station.id,trading_date='2026-01-01')
        previous=Rev.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=manager.id,submitted_by_id=manager.id,submitted_at=timezone.now())
        gross=Fact.objects.create(revision_id=previous.id,classification='gross_cash_sales',amount='1000',product_type='PMS')
        cash=Fact.objects.create(revision_id=previous.id,classification='actual_remaining_cash',amount='685')
        old_expense=Fact.objects.create(revision_id=previous.id,classification='expense',amount='250',payment_method='cash')
        other_expense=Fact.objects.create(revision_id=previous.id,classification='expense',amount='40',payment_method='cash')
        source_bytes=b'prior historical receipt'
        source_evidence=Evidence.objects.create(revision_id=previous.id,financial_fact_id=old_expense.id,file=SimpleUploadedFile('historical.pdf',source_bytes),uploaded_by_id=manager.id,request_key=uuid.uuid4(),sha256=hashlib.sha256(source_bytes).hexdigest())
        draft=Rev.objects.create(day_id=day.id,stage='financial',status='draft',created_by_id=manager.id,draft_owner_id=manager.id,previous_revision_id=previous.id,correction_reason='Correct prior facts')
        new_expense=Fact.objects.create(revision_id=draft.id,classification='expense',amount='25',payment_method='cash')
        another_new=Fact.objects.create(revision_id=draft.id,classification='expense',amount='5',payment_method='cash')
        new_bytes=b'new unrelated receipt'
        evidence=Evidence.objects.create(revision_id=draft.id,financial_fact_id=new_expense.id,file=SimpleUploadedFile('new.pdf',new_bytes),uploaded_by_id=manager.id,request_key=uuid.uuid4(),sha256=hashlib.sha256(new_bytes).hexdigest())
        foreign_day=Day.objects.create(station_id=foreign_station.id,trading_date='2026-01-01')
        foreign_rev=Rev.objects.create(day_id=foreign_day.id,stage='financial',created_by_id=foreign.id)
        foreign_fact=Fact.objects.create(revision_id=foreign_rev.id,classification='expense',amount='1')
        ex=MigrationExecutor(connection); ex.migrate(through)
        ex=MigrationExecutor(connection); ex.migrate(latest)
        client=APIClient(); client.force_authenticate(User.objects.get(pk=manager.id))
        endpoint=f'/api/stage-revisions/{draft.id}/restore-financial-lineage/'
        client.force_authenticate(User.objects.get(pk=foreign.id))
        self.assertEqual(client.post(endpoint,{'expected_version':1,'source_fact':old_expense.id},format='json').status_code,404)
        client.force_authenticate(User.objects.get(pk=other.id))
        self.assertEqual(client.post(endpoint,{'expected_version':1,'source_fact':old_expense.id},format='json').status_code,404)
        client.force_authenticate(User.objects.get(pk=manager.id))
        self.assertEqual(client.post(endpoint,{'expected_version':1,'source_fact':foreign_fact.id},format='json').status_code,400)
        # Two previously unlinked rows cannot claim the same source in one PATCH.
        duplicate=client.patch(f'/api/stage-revisions/{draft.id}/',{'expected_version':1,'notes':'must roll back',
            'financial_facts':[{'id':new_expense.id,'source_fact':old_expense.id,'amount':'25'},
                               {'id':another_new.id,'source_fact':old_expense.id,'amount':'5'}]},format='json')
        self.assertEqual(duplicate.status_code,400)
        self.assertIsNone(StageFinancialFact.objects.get(pk=new_expense.id).source_fact_id)
        self.assertIsNone(StageFinancialFact.objects.get(pk=another_new.id).source_fact_id)
        unchanged=client.get(f'/api/stage-revisions/{draft.id}/').data
        self.assertEqual(unchanged['version'],1); self.assertEqual(unchanged['notes'],'')
        self.assertEqual(StageFinancialFact.objects.get(pk=new_expense.id).amount,Decimal('25'))
        self.assertFalse(FinancialLineageRecovery.objects.filter(revision_id=draft.id).exists())
        # One matching class and amount still cannot establish a source identity.
        unsafe=client.patch(f'/api/stage-revisions/{draft.id}/',{'expected_version':1,
            'financial_facts':[{'id':new_expense.id,'source_fact':old_expense.id,'amount':'25'},
                               {'id':another_new.id,'amount':'5'}]},format='json')
        self.assertEqual(unsafe.status_code,400)
        self.assertEqual(StageEvidence.objects.get(pk=evidence.id).financial_fact_id,new_expense.id)
        version=1
        with patch('daily_ops.api.stages.FinancialLineageRecovery.objects.create',side_effect=RuntimeError('audit unavailable')):
            with self.assertRaises(RuntimeError): client.post(endpoint,{'expected_version':version,'source_fact':old_expense.id},format='json')
        self.assertFalse(StageFinancialFact.objects.filter(revision_id=draft.id,source_fact_id=old_expense.id).exists())
        for source in (old_expense,other_expense,gross,cash):
            payload={'expected_version':version,'source_fact':source.id}
            result=client.post(endpoint,payload,format='json'); self.assertEqual(result.status_code,200,result.data)
            self.assertFalse(result.data['replayed']); version=result.data['version']
            retry=client.post(endpoint,payload,format='json'); self.assertEqual(retry.status_code,200,retry.data)
            self.assertTrue(retry.data['replayed']); self.assertEqual(retry.data['lineage_recovery_id'],result.data['lineage_recovery_id'])
        self.assertEqual(FinancialLineageRecovery.objects.filter(revision_id=draft.id,action='restored').count(),4)
        old_copy=StageFinancialFact.objects.get(revision_id=draft.id,source_fact_id=old_expense.id)
        new_saved=StageFinancialFact.objects.get(pk=new_expense.id)
        self.assertIsNone(new_saved.source_fact_id)
        self.assertTrue(new_saved.lineage_ambiguous)
        self.assertEqual(StageEvidence.objects.get(pk=evidence.id).financial_fact_id,new_saved.id)
        self.assertFalse(old_copy.evidence.exists())
        detail=client.get(f'/api/stage-revisions/{draft.id}/').data
        old_row=next(x for x in detail['financial_facts'] if x['id']==old_copy.id)
        new_row=next(x for x in detail['financial_facts'] if x['id']==new_saved.id)
        self.assertEqual(old_row['inherited_evidence'],[source_evidence.id]); self.assertEqual(new_row['inherited_evidence'],[])
        download=client.get(f'/api/stage-evidence/{evidence.id}/')
        self.assertEqual(b''.join(download.streaming_content),new_bytes)
        version=answer(client,detail)['version']
        submitted=client.post(f'/api/stage-revisions/{draft.id}/submit/',{'expected_version':version},format='json')
        self.assertEqual(submitted.status_code,200,submitted.data)
        self.assertEqual(len(submitted.data['financial_facts']),6)
        client.force_authenticate(User.objects.create_user(username='result-owner',station_id=station.id,role='owner'))
        result=client.post('/api/trading-days/2026-01-01/financial-reconciliation/').data
        self.assertEqual(result['status'],'partial')
        self.assertIsNone(result['cash']['expected_bank_deposit'])
        self.assertEqual(set(result['ambiguous_lineage_fact_ids']),{new_expense.id,another_new.id})
        self.assertTrue(submitted.data['revenue_review']['review_required'])
        self.assertTrue(submitted.data['revenue_review']['impact_known'])
        self.assertEqual(Decimal(result['station']['accounted_revenue']),Decimal('1000'))
        client.force_authenticate(User.objects.get(pk=manager.id))
        replay=client.post(endpoint,{'expected_version':1,'source_fact':old_expense.id},format='json')
        self.assertEqual(replay.status_code,200); self.assertTrue(replay.data['replayed'])

    def test_prior_untrusted_links_preserve_audit_without_inheriting_unrelated_evidence(self):
        old=[('daily_ops','0040_financiallineagerecovery')]
        new=MigrationExecutor(connection).loader.graph.leaf_nodes()
        ex=MigrationExecutor(connection); ex.migrate(old); apps=ex.loader.project_state(old).apps
        Station=apps.get_model('daily_ops','Station'); OldUser=apps.get_model('daily_ops','User')
        Day=apps.get_model('daily_ops','TradingDay'); Rev=apps.get_model('daily_ops','StageRevision')
        Fact=apps.get_model('daily_ops','StageFinancialFact'); Evidence=apps.get_model('daily_ops','StageEvidence')
        Recovery=apps.get_model('daily_ops','FinancialLineageRecovery'); Calc=apps.get_model('daily_ops','FinancialCalculation')
        Review=apps.get_model('daily_ops','FinancialCorrectionReview')
        station=Station.objects.create(name='Prior unsafe links'); owner=OldUser.objects.create(username='unsafe-owner',station_id=station.id,role='owner')
        def make_evidence(revision,fact,content):
            return Evidence.objects.create(revision_id=revision.id,financial_fact_id=fact.id,file=SimpleUploadedFile('receipt.pdf',content),uploaded_by_id=owner.id,request_key=uuid.uuid4(),sha256=hashlib.sha256(content).hexdigest())
        # A previously submitted correction and its descendant must keep facts,
        # but must not expose evidence across the untrusted link.
        day=Day.objects.create(station_id=station.id,trading_date='2026-01-01')
        first=Rev.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=owner.id,submitted_by_id=owner.id,submitted_at=timezone.now())
        source=Fact.objects.create(revision_id=first.id,classification='expense',amount=250)
        source_evidence=make_evidence(first,source,b'historical source')
        corrected=Rev.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=owner.id,submitted_by_id=owner.id,submitted_at=timezone.now(),previous_revision_id=first.id,correction_reason='Old correction')
        linked=Fact.objects.create(revision_id=corrected.id,source_fact_id=source.id,classification='expense',amount=25)
        own_evidence=make_evidence(corrected,linked,b'unrelated receipt')
        event=Recovery.objects.create(revision_id=corrected.id,source_fact_id=source.id,fact_id=linked.id,actor_id=owner.id,action='linked',reason='Old correction')
        descendant=Rev.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=owner.id,submitted_by_id=owner.id,submitted_at=timezone.now(),previous_revision_id=corrected.id,correction_reason='Later correction')
        later=Fact.objects.create(revision_id=descendant.id,source_fact_id=linked.id,classification='expense',amount=25)
        calculation=Calc.objects.create(station_id=station.id,trading_date=day.trading_date,financial_revision_id=descendant.id,calculated_by_id=owner.id,status='available',payload={'old':'preserved'})
        review=Review.objects.create(revision_id=corrected.id,previous_revision_id=first.id,actor_id=owner.id,submitted_at=corrected.submitted_at,reason='Old correction',impact_known=True,original_sales=100,corrected_sales=140,sales_change=40,original_sales_by_product={},corrected_sales_by_product={},sales_change_by_product={},original_facts=[],corrected_facts=[],reviewed_by_id=owner.id,reviewed_at=timezone.now(),review_note='Earlier review')
        # An unsubmitted previously linked fact is detached, not deleted. Its
        # separate historical source can then be restored without moving evidence.
        draft_day=Day.objects.create(station_id=station.id,trading_date='2026-01-02')
        draft_prev=Rev.objects.create(day_id=draft_day.id,stage='financial',status='submitted',created_by_id=owner.id,submitted_by_id=owner.id,submitted_at=timezone.now())
        draft_source=Fact.objects.create(revision_id=draft_prev.id,classification='expense',amount=90)
        draft=Rev.objects.create(day_id=draft_day.id,stage='financial',created_by_id=owner.id,draft_owner_id=owner.id,previous_revision_id=draft_prev.id,correction_reason='Draft correction')
        draft_fact=Fact.objects.create(revision_id=draft.id,source_fact_id=draft_source.id,classification='expense',amount=10)
        draft_receipt=make_evidence(draft,draft_fact,b'draft unrelated receipt')
        draft_event=Recovery.objects.create(revision_id=draft.id,source_fact_id=draft_source.id,fact_id=draft_fact.id,actor_id=owner.id,action='linked',reason='Draft correction')
        ex=MigrationExecutor(connection); ex.migrate(new)
        linked_current=StageFinancialFact.objects.get(pk=linked.id); later_current=StageFinancialFact.objects.get(pk=later.id)
        self.assertTrue(linked_current.source_link_untrusted); self.assertTrue(linked_current.lineage_ambiguous)
        self.assertEqual(linked_current.source_fact_id,source.id); self.assertTrue(later_current.lineage_ambiguous)
        from daily_ops.models import FinancialCalculation, FinancialCorrectionReview
        saved=FinancialCalculation.objects.get(pk=calculation.id)
        self.assertFalse(saved.current); self.assertEqual(saved.payload,{'old':'preserved'})
        self.assertTrue(FinancialCorrectionReview.objects.filter(revision_id=descendant.id,impact_known=False).exists())
        self.assertTrue(FinancialLineageRecovery.objects.filter(pk=event.id,source_fact_id=source.id).exists())
        client=APIClient(); client.force_authenticate(User.objects.get(pk=owner.id))
        detail=client.get(f'/api/stage-revisions/{corrected.id}/').data
        self.assertEqual(detail['financial_facts'][0]['inherited_evidence'],[])
        later_detail=client.get(f'/api/stage-revisions/{descendant.id}/').data
        self.assertEqual(later_detail['financial_facts'][0]['inherited_evidence'],[own_evidence.id])
        self.assertNotIn(source_evidence.id,later_detail['financial_facts'][0]['inherited_evidence'])
        review_response=client.get(f'/api/station/financial-correction-reviews/{review.id}/review/').data
        self.assertTrue(review_response['impact_known']); self.assertEqual(Decimal(review_response['sales_change']),40)
        self.assertTrue(review_response['lineage_resolution_required'])
        self.assertEqual(review_response['review_note'],'Earlier review')
        self.assertIn(review.id,[item['id'] for item in client.get('/api/station/financial-correction-reviews/',{'pending':'true'}).data])
        self.assertIsNone(review_response['recorded_impact_before_lineage_review'])
        draft_current=StageFinancialFact.objects.get(pk=draft_fact.id)
        self.assertIsNone(draft_current.source_fact_id); self.assertTrue(draft_current.lineage_ambiguous)
        self.assertEqual(StageEvidence.objects.get(pk=draft_receipt.id).financial_fact_id,draft_fact.id)
        self.assertTrue(FinancialLineageRecovery.objects.filter(pk=draft_event.id).exists())
        restored=client.post(f'/api/stage-revisions/{draft.id}/restore-financial-lineage/',{'expected_version':1,'source_fact':draft_source.id},format='json')
        self.assertEqual(restored.status_code,200,restored.data)
        self.assertEqual(FinancialLineageRecovery.objects.filter(revision_id=draft.id,source_fact_id=draft_source.id).count(),2)
