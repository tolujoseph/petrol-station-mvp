from decimal import Decimal
from uuid import uuid4
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from daily_ops.models import StageFinancialFact, StageRevision, User
from daily_ops.tests import test_stages_api
from daily_ops.tests.answers import answer


class FinancialFactLineageTests(TestCase):
    setUp = test_stages_api.StageAPITests.setUp
    create = test_stages_api.StageAPITests.create
    patch = test_stages_api.StageAPITests.patch
    submit = test_stages_api.StageAPITests.submit

    def test_partial_configuration_preserves_cash_expense_evidence_and_correction(self):
        rev=self.create(stage='financial')
        rev=self.patch(rev,financial_facts=[{'classification':'gross_cash_sales','amount':'1000.01'}, {'classification':'actual_remaining_cash','amount':'750.01'}, {'classification':'expense','amount':'250','payment_method':'cash'}])
        expense=next(x for x in rev['financial_facts'] if x['classification']=='expense')
        evidence=self.api.post(f'/api/stage-revisions/{rev["id"]}/evidence/', {'financial_fact':str(expense['id']), 'idempotency_key':str(uuid4()), 'image':SimpleUploadedFile('receipt.pdf',b'receipt')},format='multipart')
        self.assertEqual(evidence.status_code,201,evidence.data)
        self.api.force_authenticate(self.owner)
        configured=self.api.post('/api/station/financial-fields/',{'effective_from':'2026-02-01','name':'Customer repayment','classification':'repayment'},format='json'); self.assertEqual(configured.status_code,201)
        self.api.force_authenticate(self.manager)
        items=[{'id':row['id'],'amount':row['amount']} for row in rev['financial_facts']]
        items.append({'field_version':configured.data['id'],'amount':'750'})
        rev=self.patch(rev,financial_facts=items)
        official=self.submit(rev)
        calc='/api/trading-days/2026-02-01/financial-reconciliation/'
        self.api.force_authenticate(self.owner)
        before=self.api.post(calc).data
        self.api.force_authenticate(self.manager)
        self.assertEqual(Decimal(before['cash']['expected_bank_deposit']),Decimal('750.01'))
        correction=self.create(stage='financial',reason='Correct notes',expected_official_revision=official['id'])
        self.assertEqual(len(correction['financial_facts']),4)
        corrected_expense=next(x for x in correction['financial_facts'] if x['classification']=='expense')
        self.assertEqual(corrected_expense['source_fact_id'],expense['id'])
        self.assertEqual(corrected_expense['inherited_evidence'],[evidence.data['id']])
        corrected=self.submit(correction)
        self.api.force_authenticate(self.owner); after=self.api.post(calc).data; self.api.force_authenticate(self.manager)
        self.assertEqual(Decimal(after['cash']['expected_bank_deposit']),Decimal('750.01'))
        self.assertEqual(after['cash'],before['cash'])
        self.assertEqual(self.api.get(f'/api/stage-evidence/{evidence.data["id"]}/').status_code,200)
        self.assertEqual(StageFinancialFact.objects.filter(revision_id=official['id']).count(),4)
        self.assertEqual(corrected['previous_revision'],official['id'])

    def test_preconfiguration_draft_remains_usable_and_submission_checks_versions(self):
        rev=self.create(stage='financial')
        rev=self.patch(rev,financial_facts=[{'classification':'gross_cash_sales','amount':'5'},{'classification':'actual_remaining_cash','amount':'4'}])
        self.api.force_authenticate(self.owner)
        field=self.api.post('/api/station/financial-fields/',{'effective_from':'2026-02-01','name':'Repayment','classification':'repayment'},format='json').data
        self.api.force_authenticate(self.manager)
        rows=[{'id':x['id'],'amount':x['amount']} for x in rev['financial_facts']]
        rows.extend([{'classification':'expense','amount':'1','payment_method':'cash'}, {'field_version':field['id'],'amount':'2'}])
        rev=self.patch(rev,financial_facts=rows)
        rev=answer(self.api,rev)
        linked=next(x for x in rev['financial_facts'] if x['classification']=='repayment')
        StageFinancialFact.objects.filter(pk=linked['id']).update(classification='pos_sales')
        response=self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/',{'expected_version':rev['version']},format='json')
        self.assertEqual(response.status_code,400); self.assertEqual(StageRevision.objects.get(pk=rev['id']).status,'draft')
        StageFinancialFact.objects.filter(pk=linked['id']).update(classification='repayment')
        self.assertEqual(self.submit(rev)['status'],'submitted')

    def test_old_correction_draft_can_restore_missing_fact_explicitly(self):
        rev=self.create(stage='financial'); rev=self.patch(rev,financial_facts=[{'classification':'gross_cash_sales','amount':'30'},{'classification':'actual_remaining_cash','amount':'20'},{'classification':'expense','amount':'10','payment_method':'cash'}]); official=self.submit(rev)
        draft=self.create(stage='financial',reason='Fix',expected_official_revision=official['id'])
        missing=next(x for x in draft['financial_facts'] if x['classification']=='expense')
        StageFinancialFact.objects.filter(pk=missing['id']).delete()
        url=f'/api/stage-revisions/{draft["id"]}/submit/'
        self.assertEqual(self.api.post(url,{'expected_version':draft['version']},format='json').status_code,400)
        response=self.api.post(f'/api/stage-revisions/{draft["id"]}/restore-financial-lineage/',{'expected_version':draft['version'],'source_fact':missing['source_fact_id']},format='json')
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(self.api.post(url,{'expected_version':response.data['version']},format='json').status_code,200)

    def test_indirect_reclassification_is_indistinguishable_from_separate_transactions(self):
        rev=self.create(stage='financial'); rev=self.patch(rev,financial_facts=[{'classification':'gross_cash_sales','amount':'1'},{'classification':'actual_remaining_cash','amount':'1'},{'classification':'repayment','amount':'750'}]); official=self.submit(rev)
        correction=self.create(stage='financial',reason='Correct recorded amounts',expected_official_revision=official['id'])
        facts=[{'id':x['id'],'amount':('0' if x['classification']=='repayment' else x['amount'])} for x in correction['financial_facts']]
        facts.append({'classification':'pos_sales','amount':'750'})
        changed=self.patch(correction,financial_facts=facts,confirmed_none=['sales_transfer','credit_sales','expense'])
        self.assertEqual(self.submit(changed)['status'],'submitted')
        self.assertEqual(StageFinancialFact.objects.get(revision_id=official['id'],classification='repayment').amount,750)

    def test_existing_lineage_cannot_be_reassigned_to_another_source(self):
        rev=self.create(stage='financial')
        rev=self.patch(rev,financial_facts=[{'classification':'gross_cash_sales','amount':'30'}, {'classification':'actual_remaining_cash','amount':'20'}, {'classification':'expense','amount':'10','payment_method':'cash'}])
        official=self.submit(rev)
        draft=self.create(stage='financial',reason='Review recorded facts',expected_official_revision=official['id'])
        expense=next(x for x in draft['financial_facts'] if x['classification']=='expense')
        cash=next(x for x in draft['financial_facts'] if x['classification']=='gross_cash_sales')
        facts=[{'id':x['id'],'amount':x['amount'], **({'source_fact':cash['source_fact_id']} if x['id']==expense['id'] else {})} for x in draft['financial_facts']]
        response=self.api.patch(f'/api/stage-revisions/{draft["id"]}/',{'expected_version':draft['version'],'financial_facts':facts},format='json')
        self.assertEqual(response.status_code,400)
        self.assertEqual(StageFinancialFact.objects.get(pk=expense['id']).source_fact_id,expense['source_fact_id'])

    def test_older_amended_draft_cannot_be_linked_by_matching_classification(self):
        rev=self.create(stage='financial')
        rev=self.patch(rev,financial_facts=[{'classification':'gross_cash_sales','amount':'30'},{'classification':'actual_remaining_cash','amount':'20'},{'classification':'expense','amount':'10','payment_method':'cash'}])
        official=self.submit(rev)
        draft=self.create(stage='financial',reason='Fix expense',expected_official_revision=official['id'])
        expense=next(x for x in draft['financial_facts'] if x['classification']=='expense')
        StageFinancialFact.objects.filter(pk=expense['id']).update(source_fact=None,amount=9,lineage_ambiguous=True)
        facts=[{'id':x['id'],'amount':('9' if x['id']==expense['id'] else x['amount']), **({'source_fact':expense['source_fact_id']} if x['id']==expense['id'] else {})} for x in draft['financial_facts']]
        attempted=self.api.patch(f'/api/stage-revisions/{draft["id"]}/',{'expected_version':draft['version'],'financial_facts':facts},format='json')
        self.assertEqual(attempted.status_code,400)
        restored=self.api.post(f'/api/stage-revisions/{draft["id"]}/restore-financial-lineage/',{'expected_version':draft['version'],'source_fact':expense['source_fact_id']},format='json')
        self.assertEqual(restored.status_code,200,restored.data)
        self.assertEqual(self.submit(restored.data)['status'],'submitted')
        self.assertEqual(StageFinancialFact.objects.filter(revision_id=draft['id'],classification='expense').count(),2)
        self.api.force_authenticate(self.owner)
        result=self.api.post('/api/trading-days/2026-02-01/financial-reconciliation/').data
        self.api.force_authenticate(self.manager)
        self.assertEqual(result['status'],'partial')
        self.assertIn(expense['id'],result['ambiguous_lineage_fact_ids'])
        self.assertIsNone(result['cash']['expected_bank_deposit'])


class FinancialLineageMigrationTests(TransactionTestCase):
    def tearDown(self):
        ex=MigrationExecutor(connection); ex.migrate(ex.loader.graph.leaf_nodes()); super().tearDown()
    def test_existing_facts_do_not_gain_fabricated_lineage(self):
        old=[('daily_ops','0037_invalidate_financial_coverage_results')]; new=[('daily_ops','0038_stagefinancialfact_source_fact_and_more')]
        ex=MigrationExecutor(connection); ex.migrate(old); apps=ex.loader.project_state(old).apps
        station=apps.get_model('daily_ops','Station').objects.create(name='Old station')
        user=apps.get_model('daily_ops','User').objects.create(username='old-lineage',station_id=station.id)
        day=apps.get_model('daily_ops','TradingDay').objects.create(station_id=station.id,trading_date='2026-01-01')
        rev=apps.get_model('daily_ops','StageRevision').objects.create(day_id=day.id,stage='financial',created_by_id=user.id)
        fact=apps.get_model('daily_ops','StageFinancialFact').objects.create(revision_id=rev.id,classification='expense',amount='250')
        ex=MigrationExecutor(connection); ex.migrate(new); apps=ex.loader.project_state(new).apps
        saved=apps.get_model('daily_ops','StageFinancialFact').objects.get(pk=fact.id)
        self.assertIsNone(saved.source_fact_id); self.assertEqual(saved.amount,250)
