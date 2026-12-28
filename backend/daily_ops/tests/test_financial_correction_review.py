from decimal import Decimal
from unittest.mock import patch
from django.test import TestCase, TransactionTestCase
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from daily_ops.models import FinancialCalculation, FinancialCorrectionReview, StageRevision
from daily_ops.tests import test_stages_api
from daily_ops.tests.answers import answer


class FinancialCorrectionReviewTests(TestCase):
    setUp=test_stages_api.StageAPITests.setUp
    create=test_stages_api.StageAPITests.create
    patch=test_stages_api.StageAPITests.patch
    submit=test_stages_api.StageAPITests.submit

    def original(self):
        rev=self.create(stage='financial')
        rev=self.patch(rev,financial_facts=[{'classification':'gross_cash_sales','amount':'100'}, {'classification':'actual_remaining_cash','amount':'75'}, {'classification':'repayment','amount':'750'}, {'classification':'expense','amount':'25','payment_method':'cash'}])
        return self.submit(rev)

    def test_repayment_to_pos_is_flagged_and_visible_with_financial_results(self):
        first=self.original()
        draft=self.create(stage='financial',reason='Correct recorded transactions',expected_official_revision=first['id'])
        items=[{'id':f['id'],'amount':('0' if f['classification']=='repayment' else f['amount'])} for f in draft['financial_facts']]
        items.append({'classification':'pos_sales','amount':'750'})
        edited=self.patch(draft,financial_facts=items,confirmed_none=['sales_transfer','credit_sales']); submitted=self.submit(edited)
        flag=submitted['revenue_review']
        self.assertTrue(flag['review_required']); self.assertEqual(Decimal(flag['original_sales']),100)
        self.assertEqual(Decimal(flag['corrected_sales']),850); self.assertEqual(Decimal(flag['sales_change']),750)
        self.assertEqual(flag['actor'],self.manager.id); self.assertEqual(flag['reason'],'Correct recorded transactions')
        self.assertTrue(flag['submitted_at']); self.assertEqual(flag['previous_revision'],first['id'])
        self.assertEqual(next(x['amount'] for x in flag['original_facts'] if x['classification']=='repayment'),'750.00')
        self.assertEqual(next(x['amount'] for x in flag['corrected_facts'] if x['classification']=='repayment'),'0.00')
        self.assertEqual(next(x['amount'] for x in flag['corrected_facts'] if x['classification']=='pos_sales'),'750.00')
        self.api.force_authenticate(self.owner)
        result=self.api.post('/api/trading-days/2026-02-01/financial-reconciliation/').data
        self.api.force_authenticate(self.manager)
        self.assertEqual(result['revenue_review']['id'],flag['id'])
        self.assertEqual(Decimal(result['station']['accounted_revenue']),850)
        self.assertEqual(self.api.post(f'/api/stage-revisions/{draft["id"]}/submit/',{'expected_version':edited['version']},format='json').status_code,200)
        self.assertEqual(FinancialCorrectionReview.objects.count(),1)
        self.assertEqual(self.api.get('/api/station/financial-correction-reviews/').status_code,404)
        self.api.force_authenticate(self.foreign)
        self.assertEqual(self.api.get('/api/station/financial-correction-reviews/').data,[])
        self.assertEqual(self.api.post(f'/api/station/financial-correction-reviews/{flag["id"]}/review/',{'note':'Seen'},format='json').status_code,404)
        self.api.force_authenticate(self.owner)
        self.assertEqual(self.api.get('/api/station/financial-correction-reviews/',{'pending':'true'}).data[0]['id'],flag['id'])
        reviewed=self.api.post(f'/api/station/financial-correction-reviews/{flag["id"]}/review/',{'note':'Checked source documents'},format='json')
        self.assertEqual(reviewed.status_code,200); self.assertFalse(reviewed.data['review_required'])
        self.assertEqual(reviewed.data['reviewed_by'],self.owner.id); self.assertTrue(reviewed.data['reviewed_at'])
        self.assertEqual(self.api.post(f'/api/station/financial-correction-reviews/{flag["id"]}/review/',{'note':'Checked source documents'},format='json').status_code,200)
        self.assertEqual(self.api.post(f'/api/station/financial-correction-reviews/{flag["id"]}/review/',{'note':'Changed'},format='json').status_code,400)
        self.assertEqual(self.api.get('/api/station/financial-correction-reviews/',{'pending':'true'}).data,[])
        self.assertEqual(self.api.get('/api/trading-days/2026-02-01/financial-reconciliation/').data['revenue_review']['reviewed_by'],self.owner.id)

    def test_legitimate_sales_correction_is_flagged_but_expense_only_is_not(self):
        first=self.original(); draft=self.create(stage='financial',reason='Add separately recorded POS sale',expected_official_revision=first['id'])
        items=[{'id':f['id'],'amount':f['amount']} for f in draft['financial_facts']]+[{'classification':'pos_sales','amount':'15'}]
        submitted=self.submit(self.patch(draft,financial_facts=items,confirmed_none=['sales_transfer','credit_sales']))
        self.assertEqual(Decimal(submitted['revenue_review']['sales_change']),15)
        next_draft=self.create(stage='financial',reason='Correct receipt expense',expected_official_revision=submitted['id'])
        edited=[{'id':f['id'],'amount':('26' if f['classification']=='expense' else f['amount'])} for f in next_draft['financial_facts']]
        final=self.submit(self.patch(next_draft,financial_facts=edited))
        self.assertIsNone(final['revenue_review']); self.assertEqual(FinancialCorrectionReview.objects.count(),1)
        day=self.api.get('/api/trading-days/2026-02-01/').data
        self.assertEqual(day['stages']['financial']['pending_revenue_reviews'],1)
        self.api.force_authenticate(self.owner)
        calculated=self.api.get('/api/trading-days/2026-02-01/financial-reconciliation/').data
        self.assertEqual(calculated['financial_revision'],final['id']); self.assertEqual(len(calculated['pending_revenue_reviews']),1)
        FinancialCalculation.objects.update(current=False)
        unavailable=self.api.get('/api/trading-days/2026-02-01/financial-reconciliation/').data
        self.assertEqual(unavailable['status'],'unavailable'); self.assertEqual(len(unavailable['pending_revenue_reviews']),1)
        recalculated=self.api.post('/api/trading-days/2026-02-01/financial-reconciliation/').data
        self.assertEqual(recalculated['pending_revenue_reviews'][0]['id'],submitted['revenue_review']['id'])
        self.api.force_authenticate(self.owner)
        self.assertEqual(len(self.api.get('/api/station/financial-correction-reviews/',{'pending':'true'}).data),1)

    def test_uncertain_classification_is_reviewed_without_inventing_impact(self):
        first=self.original(); draft=self.create(stage='financial',reason='Add unresolved transaction',expected_official_revision=first['id'])
        items=[{'id':f['id'],'amount':f['amount']} for f in draft['financial_facts']]+[{'classification':'other','amount':'5'}]
        review=self.submit(self.patch(draft,financial_facts=items))['revenue_review']
        self.assertTrue(review['review_required']); self.assertFalse(review['impact_known']); self.assertIsNone(review['sales_change'])

    def test_unchanged_station_sales_with_product_reattribution_is_flagged(self):
        rev=self.create(stage='financial')
        rev=self.patch(rev,financial_facts=[{'classification':'gross_cash_sales','product_type':'PMS','amount':'100'}, {'classification':'actual_remaining_cash','amount':'100'}])
        first=self.submit(rev)
        draft=self.create(stage='financial',reason='Correct product attribution',expected_official_revision=first['id'])
        items=[{'id':f['id'],'amount':f['amount'], **({'product_type':'AGO'} if f['classification']=='gross_cash_sales' else {})} for f in draft['financial_facts']]
        flag=self.submit(self.patch(draft,financial_facts=items))['revenue_review']
        self.assertEqual(Decimal(flag['sales_change']),0)
        self.assertEqual(Decimal(flag['sales_change_by_product']['PMS']),-100)
        self.assertEqual(Decimal(flag['sales_change_by_product']['AGO']),100)
        self.assertTrue(flag['review_required'])

    def test_review_write_failure_rolls_back_submission(self):
        first=self.original(); draft=self.create(stage='financial',reason='Correct POS',expected_official_revision=first['id'])
        items=[{'id':f['id'],'amount':f['amount']} for f in draft['financial_facts']]+[{'classification':'pos_sales','amount':'1'}]
        draft=self.patch(draft,financial_facts=items,confirmed_none=['sales_transfer','credit_sales'])
        draft=answer(self.api,draft)
        with patch('daily_ops.services.financial_review.FinancialCorrectionReview.objects.create',side_effect=RuntimeError('failure')):
            with self.assertRaises(RuntimeError): self.api.post(f'/api/stage-revisions/{draft["id"]}/submit/',{'expected_version':draft['version']},format='json')
        self.assertEqual(StageRevision.objects.get(pk=draft['id']).status,'draft')
        self.assertEqual(self.api.get('/api/trading-days/2026-02-01/financial/official/').data['id'],first['id'])
        self.assertTrue(self.submit(draft)['revenue_review']['review_required'])

    def test_legacy_replacement_is_flagged_with_unknown_historical_impact(self):
        from daily_ops.models import DailyEntry, FinancialTransaction
        legacy=DailyEntry.objects.create(station=self.station,manager=self.manager,entry_date='2026-02-01',status='submitted',submitted_at=timezone.now())
        FinancialTransaction.objects.create(daily_entry=legacy,transaction_type='CASH_BANK',amount=500)
        draft=self.create(stage='financial',legacy_entry=legacy.id,reason='Replace historical financial facts')
        draft=self.patch(draft,financial_facts=[{'classification':'gross_cash_sales','amount':'600'}, {'classification':'actual_remaining_cash','amount':'100'}])
        submitted=self.submit(draft); review=submitted['revenue_review']
        self.assertTrue(review['review_required']); self.assertFalse(review['impact_known'])
        self.assertEqual(review['legacy_entry'],legacy.id); self.assertIsNone(review['original_sales'])
        self.assertEqual(Decimal(review['corrected_sales']),600)
        self.assertEqual(review['original_facts'][0]['legacy_transaction_type'],'CASH_BANK')


class FinancialCorrectionReviewMigrationTests(TransactionTestCase):
    def tearDown(self):
        ex=MigrationExecutor(connection); ex.migrate(ex.loader.graph.leaf_nodes()); super().tearDown()

    def test_backfill_preserves_fact_history_and_flags_prior_correction(self):
        old=[('daily_ops','0038_stagefinancialfact_source_fact_and_more')]; new=[('daily_ops','0039_financialcorrectionreview')]
        ex=MigrationExecutor(connection); ex.migrate(old); apps=ex.loader.project_state(old).apps
        station=apps.get_model('daily_ops','Station').objects.create(name='Legacy review')
        user=apps.get_model('daily_ops','User').objects.create(username='old-review',station_id=station.id)
        day=apps.get_model('daily_ops','TradingDay').objects.create(station_id=station.id,trading_date='2026-01-01')
        Rev=apps.get_model('daily_ops','StageRevision'); Fact=apps.get_model('daily_ops','StageFinancialFact')
        first=Rev.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now())
        fact=Fact.objects.create(revision_id=first.id,classification='repayment',amount=750)
        Fact.objects.create(revision_id=first.id,classification='gross_cash_sales',amount=0)
        Fact.objects.create(revision_id=first.id,classification='actual_remaining_cash',amount=0)
        corrected=Rev.objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now(),previous_revision_id=first.id,correction_reason='Review old correction')
        Fact.objects.create(revision_id=corrected.id,classification='pos_sales',amount=750)
        Fact.objects.create(revision_id=corrected.id,classification='gross_cash_sales',amount=0)
        Fact.objects.create(revision_id=corrected.id,classification='actual_remaining_cash',amount=0)
        ex=MigrationExecutor(connection); ex.migrate(new); apps=ex.loader.project_state(new).apps
        review=apps.get_model('daily_ops','FinancialCorrectionReview').objects.get(revision_id=corrected.id)
        self.assertEqual(review.sales_change,750); self.assertEqual(review.reason,'Review old correction')
        self.assertIsNone(review.reviewed_at); self.assertEqual(apps.get_model('daily_ops','StageFinancialFact').objects.get(pk=fact.id).amount,750)
