from decimal import Decimal
from django.test import TestCase, TransactionTestCase
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from daily_ops.models import (StageFinancialFact, ProductPrice, ProductSettings, ProductReconciliationSettings,
                              PhysicalCalculation, Pump, Nozzle, StageReading, User)
from daily_ops.tests import test_financial_reconciliation
from daily_ops.services.physical import calculate_day as physical_day, invalidate
from daily_ops.services.financial import calculate


class FinancialAcceptanceTests(TestCase):
    setUp = test_financial_reconciliation.FinancialReconciliationTests.setUp
    prepare = test_financial_reconciliation.FinancialReconciliationTests.prepare

    def test_unmapped_product_blocks_station_totals_but_keeps_product_subtotal(self):
        self.prepare()
        pump = Pump.objects.create(station=self.station, label='AGO pump', product_type='AGO')
        nozzle = Nozzle.objects.create(pump=pump, label='AGO nozzle')
        snap=self.rev.equipment_snapshot; snap.nozzle_ids.append(nozzle.id); snap.save()
        StageReading.objects.create(revision=self.rev, nozzle=nozzle, opening=0, closing=10)
        invalidate(self.station,self.day.trading_date,'Source revised')
        physical_day(self.station,self.day.trading_date,self.user)
        result=self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/').data
        self.assertEqual(result['status'],'partial')
        self.assertEqual(result['coverage']['applicable_products'],['AGO','PMS'])
        pms=next(p for p in result['products'] if p['product']=='PMS')
        ago=next(p for p in result['products'] if p['product']=='AGO')
        self.assertEqual(pms['status'],'available'); self.assertEqual(ago['status'],'partial')
        self.assertIsNone(result['station']['expected_revenue'])
        self.assertIsNone(result['station']['expected_net_profit'])
        self.assertEqual(Decimal(result['known_product_subtotals']['expected_revenue']),806895)
        self.assertFalse(result['coverage']['physical_complete'])

    def test_pump_opposites_are_detected_despite_zero_net(self):
        fin=self.prepare(); physical=PhysicalCalculation.objects.get(station=self.station,current=True)
        physical.payload['products'].append(dict(physical.payload['products'][0],product='AGO'))
        ProductReconciliationSettings.objects.create(station=self.station,product_type='AGO',effective_from='2025-01-01',created_by=self.user)
        for kind,amount in [('selling',1290),('landing',1197)]: ProductPrice.objects.create(station=self.station,product_type='AGO',kind=kind,amount=amount,effective_from='2025-01-01',created_by=self.user)
        fin.financial_facts.filter(classification='gross_cash_sales').update(amount=817150)
        StageFinancialFact.objects.create(revision=fin,classification='pos_sales',product_type='AGO',amount=821150)
        result=calculate(self.station,self.day.trading_date,self.rev,fin,physical)
        self.assertEqual(Decimal(result['station']['pump_net_discrepancy']),0)
        self.assertEqual(Decimal(result['station']['pump_shortages']),2000)
        self.assertEqual(Decimal(result['station']['pump_excesses']),2000)
        self.assertTrue(result['station']['pump_anomaly'])

    def test_rejected_legacy_prices_keep_exact_source(self):
        self.prepare(); ProductPrice.objects.filter(station=self.station,kind='landing').delete()
        legacy=ProductSettings.objects.create(station=self.station,product_type='PMS',selling_price=10,landing_cost=-3,effective_from='2025-12-01')
        result=self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/').data
        landing=result['products'][0]['landing_cost']
        self.assertEqual(landing['legacy_settings_id'],legacy.id)
        self.assertEqual(Decimal(landing['original_value']),-3)
        self.assertIsNone(landing['amount']); self.assertTrue(landing['rejection_reason'])
        self.assertIsNone(result['products'][0]['sales_fuel_cost'])

    def test_configuration_validation_and_configured_fact_lifecycle(self):
        fields='/api/station/financial-fields/'
        for value in ({'name':'missing'}, {'name':'null','classification':None}, {'name':'bad','classification':'not-a-kind'}, {'name':'wrong','classification':['pos_sales']}):
            self.assertEqual(self.client.post(fields,value,format='json').status_code,400)
        repayment=self.client.post(fields,{'effective_from':'2026-01-01','name':'Repayment','classification':'repayment'},format='json').data
        cash=self.client.post(fields,{'effective_from':'2026-01-01','name':'Cash','classification':'gross_cash_sales'},format='json').data
        remaining=self.client.post(fields,{'effective_from':'2026-01-01','name':'Remaining','classification':'actual_remaining_cash'},format='json').data
        manager=User.objects.create_user(username='audited-manager',station=self.station,role='manager'); self.client.force_authenticate(manager)
        day='/api/trading-days/2026-01-01/financial/draft/'
        rev=self.client.post(day,{},format='json').data; url=f'/api/stage-revisions/{rev["id"]}/'
        facts=[{'field_version':repayment['id'],'amount':'200'}, {'field_version':cash['id'],'amount':'10','product_unknown':True}, {'field_version':remaining['id'],'amount':'9'}]
        saved=self.client.patch(url,{'expected_version':rev['version'],'confirmed_none':['pos_sales','sales_transfer','credit_sales','expense'],'financial_facts':facts},format='json'); self.assertEqual(saved.status_code,200,saved.data)
        rows=saved.data['financial_facts']; repayment_row=next(x for x in rows if x['classification']=='repayment')
        attack=[{'id':x['id'],'classification':('pos_sales' if x['id']==repayment_row['id'] else x['classification']),'amount':x['amount']} for x in rows]
        self.assertEqual(self.client.patch(url,{'expected_version':saved.data['version'],'financial_facts':attack},format='json').status_code,400)
        self.assertEqual(self.client.patch(url,{'expected_version':saved.data['version'],'financial_facts':[{'classification':'pos_sales','amount':'200'}]},format='json').status_code,400)
        self.assertEqual(self.client.put(url,{},format='json').status_code,405)
        self.client.force_authenticate(self.user)
        changed=self.client.post(fields+repayment['key']+'/',{'effective_from':'2026-01-01','name':'Repayment hidden','classification':'repayment','active':False,'expected_revision':repayment['id'],'reason':'Hide'},format='json'); self.assertEqual(changed.status_code,201)
        self.client.force_authenticate(manager)
        hidden_attempt=[{'field_version':repayment['id'],'amount':'200'}]
        self.assertEqual(self.client.patch(url,{'expected_version':saved.data['version'],'financial_facts':hidden_attempt},format='json').status_code,400)
        edits=[{'id':x['id'],'amount':x['amount']} for x in rows]
        preserved=self.client.patch(url,{'expected_version':saved.data['version'],'financial_facts':edits},format='json'); self.assertEqual(preserved.status_code,200,preserved.data)
        fact=StageFinancialFact.objects.get(pk=repayment_row['id']); self.assertEqual((fact.field_version_id,fact.classification),(repayment['id'],'repayment'))
        submitted=self.client.post(f'/api/stage-revisions/{rev["id"]}/submit/',{'expected_version':preserved.data['version']},format='json'); self.assertEqual(submitted.status_code,200,submitted.data)
        correction=self.client.post(day,{'reason':'Correct amounts','expected_official_revision':rev['id']},format='json'); self.assertEqual(correction.status_code,201,correction.data)
        copied=correction.data['financial_facts']; self.assertEqual(len(copied),3)
        attempt=[{'id':x['id'],'classification':('pos_sales' if x['classification']=='repayment' else x['classification']),'amount':x['amount']} for x in copied]
        self.assertEqual(self.client.patch(f'/api/stage-revisions/{correction.data["id"]}/',{'expected_version':correction.data['version'],'financial_facts':attempt},format='json').status_code,400)
        self.assertEqual(self.client.get('/api/trading-days/2026-01-01/financial/official/').data['id'],rev['id'])
        corrected=self.client.post(f'/api/stage-revisions/{correction.data["id"]}/submit/',{'expected_version':correction.data['version']},format='json')
        self.assertEqual(corrected.status_code,200,corrected.data)
        self.client.force_authenticate(self.user)
        restored=self.client.post(fields+repayment['key']+'/',{'effective_from':'2026-01-01','name':'Corrected POS','classification':'pos_sales','active':True,'expected_revision':changed.data['id'],'reason':'Owner corrected field'},format='json')
        self.assertEqual(restored.status_code,201,restored.data)
        owner_draft=self.client.post(day,{'reason':'Correct recorded classification','expected_official_revision':correction.data['id']},format='json')
        self.assertEqual(owner_draft.status_code,201,owner_draft.data)
        corrected_rows=[]
        for row in owner_draft.data['financial_facts']:
            item={'id':row['id'],'amount':row['amount']}
            if row['classification']=='repayment': item['field_version']=restored.data['id']
            corrected_rows.append(item)
        owner_edit=self.client.patch(f'/api/stage-revisions/{owner_draft.data["id"]}/',{'expected_version':owner_draft.data['version'],'confirmed_none':['sales_transfer','credit_sales','expense'],'financial_facts':corrected_rows},format='json')
        self.assertEqual(owner_edit.status_code,200,owner_edit.data)
        self.assertIn('pos_sales',[x['classification'] for x in owner_edit.data['financial_facts']])
        self.assertEqual(StageFinancialFact.objects.get(pk=repayment_row['id']).classification,'repayment')


class CoverageMigrationTests(TransactionTestCase):
    def tearDown(self):
        ex=MigrationExecutor(connection); ex.migrate(ex.loader.graph.leaf_nodes()); super().tearDown()
    def test_prior_payload_is_preserved_and_invalidated(self):
        old=[('daily_ops','0036_financialfieldversion_and_more')]; new=[('daily_ops','0037_invalidate_financial_coverage_results')]
        ex=MigrationExecutor(connection); ex.migrate(old); apps=ex.loader.project_state(old).apps
        station=apps.get_model('daily_ops','Station').objects.create(name='Legacy financial')
        user=apps.get_model('daily_ops','User').objects.create(username='old-fin',station_id=station.id)
        calculation=apps.get_model('daily_ops','FinancialCalculation').objects.create(station_id=station.id,trading_date='2026-01-01',calculated_by_id=user.id,status='available',payload={'old':'preserved'})
        ex=MigrationExecutor(connection); ex.migrate(new); apps=ex.loader.project_state(new).apps
        row=apps.get_model('daily_ops','FinancialCalculation').objects.get(pk=calculation.id)
        self.assertFalse(row.current); self.assertEqual(row.payload,{'old':'preserved'}); self.assertTrue(row.invalidated_at)
