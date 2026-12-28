from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient
from daily_ops.models import (FinancialAmbiguityResolution, FinancialCalculation, StageFinancialFact, StageRevision, User)
from daily_ops.tests import test_financial_reconciliation
from daily_ops.tests.answers import answer


class FinancialAmbiguityResolutionTests(TestCase):
    setUp=test_financial_reconciliation.FinancialReconciliationTests.setUp
    prepare=test_financial_reconciliation.FinancialReconciliationTests.prepare
    url='/api/trading-days/2026-01-01/financial-ambiguity-resolutions/'
    calc='/api/trading-days/2026-01-01/financial-reconciliation/'

    def payload(self, fin, facts):
        return {'expected_revision':fin.id,'idempotency_key':str(uuid4()),'reason':'Owner reviewed original records',
                'decisions':[{'fact_id':fact.id,'decision':decision,'reason':'Verified supporting records'} for fact,decision in facts]}

    def test_expense_only_does_not_hide_sales_or_gross_and_duplicate_resolution(self):
        fin=self.prepare()
        expense=StageFinancialFact.objects.create(revision=fin,classification='expense',amount=250,product_type='PMS',payment_method='cash',lineage_ambiguous=True)
        before=self.client.post(self.calc).data
        self.assertEqual(before['status'],'partial')
        self.assertEqual(Decimal(before['station']['accounted_revenue']),800000)
        self.assertEqual(Decimal(before['station']['expected_revenue']),806895)
        self.assertEqual(Decimal(before['station']['expected_gross_profit']),88695)
        self.assertIsNone(before['station']['operating_expenses']); self.assertIsNone(before['station']['expected_net_profit'])
        self.assertIsNone(before['cash']['expected_bank_deposit'])
        self.assertEqual(Decimal(before['known_financial_subtotals']['operating_expenses']),18500)
        inspect=self.client.get(self.url).data
        self.assertEqual(inspect['official_revision'],fin.id)
        self.assertTrue(next(f for f in inspect['submission']['financial_facts'] if f['id']==expense.id)['lineage_ambiguity_reason'])
        payload=self.payload(fin,[(expense,'duplicate')]); response=self.client.post(self.url,payload,format='json')
        self.assertEqual(response.status_code,201,response.data)
        self.assertEqual(response.data['calculation']['status'],'available')
        self.assertEqual(response.data['financial_impact']['before']['id'],before['id'])
        self.assertEqual(Decimal(response.data['financial_impact']['after']['station']['expected_net_profit']),70195)
        self.assertEqual(response.data['decisions'][0]['original']['amount'],'250.00')
        self.assertEqual(Decimal(response.data['decisions'][0]['expense_change_from_recorded_inclusion']),-250)
        expense.refresh_from_db(); self.assertTrue(expense.lineage_ambiguous); self.assertEqual(expense.amount,250)
        result=self.client.get(self.calc).data
        self.assertEqual(Decimal(result['station']['expected_net_profit']),70195)
        self.assertEqual(Decimal(result['cash']['expected_bank_deposit']),781500)
        self.assertFalse(FinancialCalculation.objects.get(pk=before['id']).current)
        self.assertEqual(len(self.client.get(self.calc,{'history':'true'}).data),2)
        again=self.client.post(self.url,payload,format='json'); self.assertEqual(again.status_code,200); self.assertTrue(again.data['replayed'])
        bad={**payload,'reason':'Different'}; self.assertEqual(self.client.post(self.url,bad,format='json').status_code,400)
        self.assertEqual(FinancialAmbiguityResolution.objects.count(),1)
        # Subsequent manager corrections retain the exclusion and source lineage.
        from daily_ops.models import User
        manager=User.objects.create_user(username='resolution-manager',station=self.station,role='manager'); self.client.force_authenticate(manager)
        official=response.data['revision']
        draft=self.client.post('/api/trading-days/2026-01-01/financial/draft/',{'expected_official_revision':official,'reason':'Update notes'},format='json')
        self.assertEqual(draft.status_code,201,draft.data)
        answered=answer(self.client,draft.data)
        excluded=next(f for f in draft.data['financial_facts'] if f['source_fact_id']==response.data['decisions'][0]['result_fact_id'])
        self.assertEqual(excluded['financial_effect'],'excluded'); self.assertFalse(excluded['lineage_ambiguous'])
        self.assertEqual(self.client.post(f'/api/stage-revisions/{draft.data["id"]}/submit/',{'expected_version':answered['version']},format='json').status_code,200)
        self.client.force_authenticate(self.user)
        after=self.client.post(self.calc).data; self.assertEqual(Decimal(after['station']['expected_net_profit']),70195)

    def test_sales_and_expense_dependencies_and_partial_then_combined_resolution(self):
        fin=self.prepare()
        sale=StageFinancialFact.objects.create(revision=fin,classification='gross_cash_sales',amount=100,product_type='PMS',lineage_ambiguous=True)
        expense=StageFinancialFact.objects.create(revision=fin,classification='expense',amount=20,product_type='PMS',payment_method='cash',lineage_ambiguous=True)
        before=self.client.post(self.calc).data
        self.assertIsNone(before['station']['accounted_revenue']); self.assertIsNone(before['station']['expected_net_discrepancy'])
        self.assertIsNone(before['station']['operating_expenses']); self.assertIsNone(before['cash']['gross_cash_sales'])
        self.assertEqual(Decimal(before['known_financial_subtotals']['accounted_revenue']),800000)
        self.assertEqual(Decimal(before['station']['expected_gross_profit']),88695)
        payload=self.payload(fin,[(sale,'independent'),(expense,'superseded')])
        with patch('daily_ops.api.financial_resolution.calculate_day',side_effect=RuntimeError('failure')):
            response=self.client.post(self.url,payload,format='json')
        self.assertEqual(response.status_code,201,response.data); self.assertEqual(response.data['calculation']['status'],'unavailable')
        self.assertFalse(FinancialCalculation.objects.get(pk=before['id']).current)
        self.assertEqual(StageFinancialFact.objects.get(pk=sale.id).amount,100)
        retry=self.client.post(self.url,payload,format='json'); self.assertEqual(retry.status_code,200)
        self.assertTrue(retry.data['replayed']); self.assertEqual(retry.data['calculation']['status'],'available')
        result=self.client.get(self.calc).data
        self.assertEqual(Decimal(result['station']['accounted_revenue']),800100)
        self.assertEqual(Decimal(result['station']['operating_expenses']),18500)
        self.assertEqual(FinancialAmbiguityResolution.objects.count(),1)

    def test_partial_decision_retains_remaining_ambiguity_until_next_resolution(self):
        fin=self.prepare()
        sale=StageFinancialFact.objects.create(revision=fin,classification='pos_sales',amount=10,product_type='PMS',lineage_ambiguous=True)
        expense=StageFinancialFact.objects.create(revision=fin,classification='expense',amount=20,product_type='PMS',payment_method='cash',lineage_ambiguous=True)
        first=self.client.post(self.url,self.payload(fin,[(expense,'independent')]),format='json')
        self.assertEqual(first.status_code,201,first.data); self.assertEqual(first.data['calculation']['status'],'partial')
        interim=self.client.get(self.calc).data
        self.assertEqual(Decimal(interim['station']['operating_expenses']),18520)
        self.assertIsNone(interim['station']['accounted_revenue'])
        current=StageRevision.objects.get(pk=first.data['revision'])
        remaining=StageFinancialFact.objects.get(revision=current,source_fact=sale)
        self.assertTrue(remaining.lineage_ambiguous)
        second=self.client.post(self.url,self.payload(current,[(remaining,'superseded')]),format='json')
        self.assertEqual(second.status_code,201,second.data); self.assertEqual(second.data['calculation']['status'],'available')
        final=self.client.get(self.calc).data
        self.assertEqual(Decimal(final['station']['accounted_revenue']),800000)
        self.assertEqual(Decimal(final['station']['operating_expenses']),18520)
        self.assertEqual(FinancialAmbiguityResolution.objects.count(),2)

    def test_cash_components_keep_independent_values(self):
        fin=self.prepare()
        actual=fin.financial_facts.get(classification='actual_remaining_cash')
        actual.lineage_ambiguous=True; actual.save(update_fields=['lineage_ambiguous'])
        StageFinancialFact.objects.create(revision=fin,classification='expense',amount=50,product_type='PMS',payment_method='bank_transfer',lineage_ambiguous=True)
        result=self.client.post(self.calc).data
        self.assertEqual(Decimal(result['station']['accounted_revenue']),800000)
        self.assertEqual(Decimal(result['cash']['cash_paid_expenses']),18500)
        self.assertEqual(Decimal(result['cash']['expected_bank_deposit']),781500)
        self.assertIsNone(result['cash']['actual_remaining_cash'])
        self.assertIsNone(result['cash']['cash_discrepancy'])
        self.assertIsNone(result['station']['operating_expenses'])

    def test_authorization_stale_and_review_acknowledgement_does_not_resolve(self):
        fin=self.prepare(); fact=StageFinancialFact.objects.create(revision=fin,classification='expense',amount=7,product_type='PMS',payment_method='cash',lineage_ambiguous=True)
        draft=self.client.post('/api/trading-days/2026-01-01/financial/draft/',{'expected_official_revision':fin.id,'reason':'Review figures'},format='json').data
        draft=answer(self.client,draft)
        submitted=self.client.post(f'/api/stage-revisions/{draft["id"]}/submit/',{'expected_version':draft['version']},format='json').data
        flag=submitted['revenue_review']; self.assertTrue(flag['lineage_resolution_required'])
        ack=self.client.post(f'/api/station/financial-correction-reviews/{flag["id"]}/review/',{'note':'Reviewed, still unresolved'},format='json')
        self.assertEqual(ack.status_code,200); self.assertTrue(ack.data['lineage_resolution_required'])
        copied=StageFinancialFact.objects.get(revision_id=submitted['id'],source_fact=fact)
        self.assertTrue(copied.lineage_ambiguous)
        payload=self.payload(StageRevision.objects.get(pk=submitted['id']),[(copied,'independent')])
        manager=User.objects.create_user(username='resolve-no',station=self.station,role='manager'); self.client.force_authenticate(manager)
        self.assertEqual(self.client.post(self.url,payload,format='json').status_code,404)
        from daily_ops.models import Station
        other=Station.objects.create(name='Foreign'); foreign=User.objects.create_user(username='resolve-foreign',station=other,role='owner'); self.client.force_authenticate(foreign)
        self.assertEqual(self.client.post(self.url,payload,format='json').status_code,400)
        self.client.force_authenticate(self.user)
        stale={**payload,'expected_revision':999999}; self.assertEqual(self.client.post(self.url,stale,format='json').status_code,400)
        self.assertTrue(StageFinancialFact.objects.get(pk=copied.id).lineage_ambiguous)
        self.assertEqual(FinancialAmbiguityResolution.objects.count(),0)

    def test_resolution_preserves_fact_evidence_and_audit_failure_rolls_back(self):
        import hashlib
        import tempfile
        from django.test import override_settings
        from django.core.files.uploadedfile import SimpleUploadedFile
        from daily_ops.models import StageEvidence
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            fin=self.prepare()
            fact=StageFinancialFact.objects.create(revision=fin,classification='expense',amount=7,product_type='PMS',payment_method='cash',lineage_ambiguous=True)
            content=b'original receipt'
            evidence=StageEvidence.objects.create(revision=fin,financial_fact=fact,file=SimpleUploadedFile('receipt.pdf',content),uploaded_by=self.user,request_key=uuid4(),sha256=hashlib.sha256(content).hexdigest())
            before=self.client.post(self.calc).data
            payload=self.payload(fin,[(fact,'independent')])
            with patch('daily_ops.api.financial_resolution.FinancialAmbiguityResolution.objects.create',side_effect=RuntimeError('audit failure')):
                with self.assertRaises(RuntimeError): self.client.post(self.url,payload,format='json')
            self.assertTrue(FinancialCalculation.objects.get(pk=before['id']).current)
            self.assertEqual(StageRevision.objects.filter(day=self.day,stage='financial',status='submitted').count(),1)
            response=self.client.post(self.url,payload,format='json'); self.assertEqual(response.status_code,201,response.data)
            revised=self.client.get(f'/api/stage-revisions/{response.data["revision"]}/').data
            carried=next(f for f in revised['financial_facts'] if f['source_fact_id']==fact.id)
            self.assertEqual(carried['inherited_evidence'],[evidence.id])
            self.assertEqual(StageEvidence.objects.get(pk=evidence.id).financial_fact_id,fact.id)


class HistoricalAmbiguityMigrationTests(TransactionTestCase):
    def tearDown(self):
        ex=MigrationExecutor(connection); ex.migrate(ex.loader.graph.leaf_nodes()); super().tearDown()

    def test_submitted_duplicate_cash_is_partial_until_owner_resolution(self):
        old=[('daily_ops','0041_stagefinancialfact_lineage_ambiguous')]; new=MigrationExecutor(connection).loader.graph.leaf_nodes()
        ex=MigrationExecutor(connection); ex.migrate(old); apps=ex.loader.project_state(old).apps
        station=apps.get_model('daily_ops','Station').objects.create(name='Historical station')
        owner=apps.get_model('daily_ops','User').objects.create(username='historical-owner',station_id=station.id,role='owner')
        day=apps.get_model('daily_ops','TradingDay').objects.create(station_id=station.id,trading_date='2026-01-01')
        Rev=apps.get_model('daily_ops','StageRevision'); Fact=apps.get_model('daily_ops','StageFinancialFact')
        first=Rev.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=owner.id,submitted_by_id=owner.id,submitted_at=timezone.now())
        original=Fact.objects.create(revision_id=first.id,classification='gross_cash_sales',amount=100)
        cash=Fact.objects.create(revision_id=first.id,classification='actual_remaining_cash',amount=100)
        corrected=Rev.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=owner.id,submitted_by_id=owner.id,submitted_at=timezone.now(),previous_revision_id=first.id,correction_reason='Historic correction')
        # Simulate a correction created before the 0041 migration was installed.
        Rev.objects.filter(pk=corrected.id).update(created_at=timezone.now()-timedelta(days=2))
        copied=Fact.objects.create(revision_id=corrected.id,source_fact_id=original.id,classification='gross_cash_sales',amount=100)
        Fact.objects.create(revision_id=corrected.id,source_fact_id=cash.id,classification='actual_remaining_cash',amount=100)
        duplicate=Fact.objects.create(revision_id=corrected.id,classification='gross_cash_sales',amount=100)
        prior=apps.get_model('daily_ops','FinancialCalculation').objects.create(station_id=station.id,trading_date='2026-01-01',financial_revision_id=corrected.id,calculated_by_id=owner.id,status='available',payload={'recorded_total':'200'})
        ex=MigrationExecutor(connection); ex.migrate(new)
        duplicate_current=StageFinancialFact.objects.get(pk=duplicate.id); self.assertTrue(duplicate_current.lineage_ambiguous)
        self.assertFalse(StageFinancialFact.objects.get(pk=copied.id).lineage_ambiguous)
        prior_current=FinancialCalculation.objects.get(pk=prior.id); self.assertFalse(prior_current.current); self.assertEqual(prior_current.payload,{'recorded_total':'200'})
        self.assertTrue(StageRevision.objects.get(pk=corrected.id).revenue_review.impact_known is False)
        client=APIClient(); client.force_authenticate(User.objects.get(pk=owner.id))
        calc='/api/trading-days/2026-01-01/financial-reconciliation/'
        result=client.post(calc).data
        self.assertEqual(result['status'],'partial'); self.assertIsNone(result['station']['accounted_revenue'])
        self.assertEqual(Decimal(result['known_financial_subtotals']['accounted_revenue']),100)
        self.assertIsNone(result['cash']['gross_cash_sales'])
        endpoint='/api/trading-days/2026-01-01/financial-ambiguity-resolutions/'
        payload={'expected_revision':corrected.id,'idempotency_key':str(uuid4()),'reason':'Owner verified historical duplication','decisions':[{'fact_id':duplicate.id,'decision':'duplicate','reason':'Same original recording confirmed'}]}
        resolved=client.post(endpoint,payload,format='json'); self.assertEqual(resolved.status_code,201,resolved.data)
        self.assertEqual(Decimal(client.get(calc).data['station']['accounted_revenue']),100)
        self.assertEqual(StageFinancialFact.objects.get(pk=duplicate.id).amount,100)
        new_fact=StageFinancialFact.objects.get(pk=resolved.data['decisions'][0]['result_fact_id'])
        self.assertEqual(new_fact.financial_effect,'excluded'); self.assertEqual(new_fact.source_fact_id,duplicate.id)

    def test_legacy_replacement_marked_but_later_new_fact_is_not(self):
        old=[('daily_ops','0041_stagefinancialfact_lineage_ambiguous')]; new=MigrationExecutor(connection).loader.graph.leaf_nodes()
        ex=MigrationExecutor(connection); ex.migrate(old); apps=ex.loader.project_state(old).apps
        station=apps.get_model('daily_ops','Station').objects.create(name='Legacy station')
        user=apps.get_model('daily_ops','User').objects.create(username='legacy-migration-owner',station_id=station.id,role='owner')
        day=apps.get_model('daily_ops','TradingDay').objects.create(station_id=station.id,trading_date='2026-01-01')
        legacy=apps.get_model('daily_ops','DailyEntry').objects.create(station_id=station.id,manager_id=user.id,entry_date='2026-01-01',status='submitted',submitted_at=timezone.now())
        Rev=apps.get_model('daily_ops','StageRevision'); Fact=apps.get_model('daily_ops','StageFinancialFact')
        replacement=Rev.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now(),legacy_entry_id=legacy.id,correction_reason='Legacy replacement')
        Rev.objects.filter(pk=replacement.id).update(created_at=timezone.now()-timedelta(days=2))
        old_cash=Fact.objects.create(revision_id=replacement.id,classification='gross_cash_sales',amount=100)
        later=Rev.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now(),previous_revision_id=replacement.id,correction_reason='New sale')
        # A correction created after 0041 used explicit source copying; a new
        # unlinked fact is independently entered under that workflow.
        future=timezone.now()+timedelta(days=1); Rev.objects.filter(pk=later.id).update(created_at=future)
        copied=Fact.objects.create(revision_id=later.id,source_fact_id=old_cash.id,classification='gross_cash_sales',amount=100)
        independent=Fact.objects.create(revision_id=later.id,classification='pos_sales',amount=25)
        ex=MigrationExecutor(connection); ex.migrate(new)
        self.assertTrue(StageFinancialFact.objects.get(pk=old_cash.id).lineage_ambiguous)
        self.assertTrue(StageFinancialFact.objects.get(pk=copied.id).lineage_ambiguous)
        self.assertFalse(StageFinancialFact.objects.get(pk=independent.id).lineage_ambiguous)
