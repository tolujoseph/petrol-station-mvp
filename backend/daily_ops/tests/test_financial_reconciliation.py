from decimal import Decimal
from unittest.mock import patch
from django.test import TestCase
from django.utils import timezone
from daily_ops.models import (FinancialCalculation, ProductPrice, StageRevision, StageFinancialFact, StageDelivery)
from daily_ops.tests import test_physical
from daily_ops.services.physical import calculate_day as physical_day


class FinancialReconciliationTests(TestCase):
    setUp = test_physical.PhysicalTests.setUp

    def prepare(self):
        self.nr.closing = 635; self.nr.save()
        StageDelivery.objects.create(revision=self.rev, tank=self.tank, delivery_date=self.day.trading_date, purchased=500, received=500)
        for kind, amount in [('selling',1290),('landing',1197)]:
            ProductPrice.objects.create(station=self.station, product_type='PMS', kind=kind, amount=amount, effective_from='2025-01-01', created_by=self.user)
        physical_day(self.station, self.day.trading_date, self.user)
        fin = StageRevision.objects.create(day=self.day, stage='financial', status='submitted', created_by=self.user, submitted_by=self.user, submitted_at=timezone.now())
        for classification, amount, product, method in [('gross_cash_sales',800000,'PMS',''), ('actual_remaining_cash',790000,'',''), ('expense',18500,'PMS','cash'), ('repayment',50000,'PMS',''), ('internal_transfer',100000,'','')]:
            StageFinancialFact.objects.create(revision=fin, classification=classification, amount=amount, product_type=product, payment_method=method)
        return fin

    def test_numerical_example_and_idempotency(self):
        self.prepare(); url='/api/trading-days/2026-01-01/financial-reconciliation/'
        r=self.client.post(url); self.assertEqual(r.status_code,201, r.data)
        p=r.data['products'][0]; station=r.data['station']
        for key, value in [('expected_revenue','806895'),('pump_revenue','819150'),('sales_fuel_cost','718200'),('expected_gross_profit','88695'),('pump_gross_profit','100950'),('expected_net_before_shared','70195'),('pump_net_before_shared','82450')]:
            self.assertEqual(Decimal(p[key]),Decimal(value),key)
        self.assertEqual(Decimal(station['accounted_revenue']),800000)
        self.assertEqual(Decimal(r.data['cash']['expected_remaining_cash']),781500)
        self.assertEqual(Decimal(r.data['cash']['cash_discrepancy']),-8500)
        self.assertEqual(self.client.post(url).data['id'],r.data['id'])
        self.assertEqual(FinancialCalculation.objects.count(),1)

    def test_missing_price_and_correction_invalidation(self):
        fin=self.prepare(); ProductPrice.objects.filter(kind='landing').delete()
        url='/api/trading-days/2026-01-01/financial-reconciliation/'
        first=self.client.post(url).data; p=first['products'][0]
        self.assertEqual(first['status'],'partial'); self.assertIsNone(p['sales_fuel_cost']); self.assertEqual(Decimal(p['expected_revenue']),806895)
        from daily_ops.services.stages import invalidate_after_revision
        invalidate_after_revision(fin)
        self.assertFalse(FinancialCalculation.objects.get(pk=first['id']).current)
        self.assertEqual(self.client.get(url,{'history':'true'}).data[0]['id'],first['id'])

    def test_shared_expense_and_storage_failure(self):
        fin=self.prepare(); StageFinancialFact.objects.create(revision=fin,classification='expense',amount=100,product_type='',payment_method='pos')
        url='/api/trading-days/2026-01-01/financial-reconciliation/'
        with patch('daily_ops.services.financial.calculate',side_effect=RuntimeError('failure')):
            with self.assertRaises(RuntimeError): self.client.post(url)
        self.assertFalse(FinancialCalculation.objects.exists()); self.assertTrue(fin.financial_facts.exists())
        data=self.client.post(url).data
        self.assertEqual(Decimal(data['products'][0]['expected_net_before_shared']),70195)
        self.assertEqual(Decimal(data['station']['expected_net_profit']),70095)
        self.assertEqual(Decimal(data['cash']['expected_remaining_cash']),781500)

    def test_fields_version_and_security(self):
        url='/api/station/financial-fields/'
        created=self.client.post(url,{'effective_from':'2026-01-01','name':'POS A','classification':'pos_sales'},format='json'); self.assertEqual(created.status_code,201,created.data)
        key=created.data['key']
        changed=self.client.post(url+key+'/',{'effective_from':'2026-01-01','name':'POS renamed','classification':'credit_sales','active':False,'expected_revision':created.data['id'],'reason':'Correct configuration'},format='json'); self.assertEqual(changed.status_code,201,changed.data)
        history=self.client.get(url+key+'/').data; self.assertEqual(len(history),2); self.assertEqual(history[1]['classification'],'pos_sales')
        from daily_ops.models import User
        manager=User.objects.create_user(username='fieldmanager',station=self.station,role='manager'); self.client.force_authenticate(manager)
        self.assertEqual(self.client.post(url,{'effective_from':'2026-01-01','name':'Bad','classification':'expense'},format='json').status_code,404)

    def test_consumption_returns_and_cash_methods(self):
        from daily_ops.models import StageMovement
        fin = self.prepare()
        # Recalculate the operational input with returned and consumed fuel.
        StageMovement.objects.create(revision=self.rev, tank=self.tank, kind='return', quantity=10, through_nozzle=True)
        StageMovement.objects.create(revision=self.rev, tank=self.tank, kind='generator', quantity=5, through_nozzle=False)
        from daily_ops.services.physical import invalidate
        invalidate(self.station, self.day.trading_date, 'Test source correction')
        physical_day(self.station, self.day.trading_date, self.user)
        StageFinancialFact.objects.create(revision=fin, classification='expense', amount=300, product_type='PMS', payment_method='bank_transfer')
        StageFinancialFact.objects.create(revision=fin, classification='credit_sales', amount=400, product_type='PMS', recipient='Customer')
        data=self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/').data
        p=data['products'][0]
        self.assertEqual(Decimal(p['sales_fuel_cost']), Decimal('595') * 1197)
        self.assertEqual(Decimal(p['non_sales_fuel_expense']), Decimal('5') * 1197)
        self.assertEqual(Decimal(p['pump_revenue']), Decimal('625') * 1290)
        self.assertEqual(Decimal(p['accounted_revenue']), 800400)
        self.assertEqual(Decimal(data['cash']['expected_remaining_cash']), 781500)
        self.assertEqual(Decimal(data['station']['total_expenses']), Decimal('18500')+300+Decimal('5')*1197)

    def test_draft_field_snapshot_remains_after_rename(self):
        field=self.client.post('/api/station/financial-fields/', {'effective_from':'2026-01-01','name':'Provider A','classification':'pos_sales'}, format='json').data
        draft=self.client.post('/api/trading-days/2026-01-01/financial/draft/',{},format='json').data
        response=self.client.patch(f'/api/stage-revisions/{draft["id"]}/', {'expected_version':draft['version'],'financial_facts':[{'field_version':field['id'],'amount':'20'}]},format='json')
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['financial_facts'][0]['classification'],'pos_sales')
        changed=self.client.post(f'/api/station/financial-fields/{field["key"]}/', {'effective_from':'2026-01-01','name':'Renamed','classification':'credit_sales','active':False,'reason':'Correct category','expected_revision':field['id']},format='json')
        self.assertEqual(changed.status_code,201)
        saved=StageFinancialFact.objects.get(revision_id=draft['id'])
        self.assertEqual((saved.classification,saved.field_version.name),('pos_sales','Provider A'))

    def test_effective_field_lifecycle_keeps_each_trading_date_classification(self):
        fields = '/api/station/financial-fields/'
        original = self.client.post(fields, {
            'effective_from': '2026-01-01', 'name': 'Provider', 'classification': 'pos_sales',
        }, format='json')
        self.assertEqual(original.status_code, 201, original.data)
        path = f'{fields}{original.data["key"]}/'
        previous = original.data
        versions = [previous]
        for effective, name, classification, active in [
            ('2026-02-01', 'Renamed', 'pos_sales', True),
            ('2026-03-01', 'Renamed', 'credit_sales', True),
            ('2026-04-01', 'Renamed', 'credit_sales', False),
            ('2099-01-01', 'Restored', 'credit_sales', True),
        ]:
            response = self.client.post(path, {
                'effective_from': effective, 'name': name, 'classification': classification,
                'active': active, 'expected_revision': previous['id'], 'reason': 'Lifecycle review',
            }, format='json')
            self.assertEqual(response.status_code, 201, response.data)
            previous = response.data
            versions.append(previous)

        self.assertEqual(self.client.get(path, {'trading_date': '2025-12-31'}).data, [])
        for day, version in zip(['2026-01-31', '2026-02-28', '2026-03-31', '2026-12-13', '2099-01-01'], versions, strict=True):
            self.assertEqual(self.client.get(path, {'trading_date': day}).data[0]['id'], version['id'])
            draft = self.client.post(f'/api/trading-days/{day}/financial/draft/', {}, format='json').data
            draft_path = f'/api/stage-revisions/{draft["id"]}/'
            body = {'expected_version': draft['version'], 'financial_facts': [{'field_version': version['id'], 'amount': '10'}]}
            patch = self.client.patch(draft_path, body, format='json')
            self.assertEqual(patch.status_code, 200 if version['active'] else 400, patch.data)
            if version['active']:
                self.assertEqual(patch.data['financial_facts'][0]['classification'], version['classification'])
                wrong = original.data['id'] if version['id'] != original.data['id'] else previous['id']
                body['expected_version'] = patch.data['version']
                body['financial_facts'][0]['field_version'] = wrong
                self.assertEqual(self.client.patch(draft_path, body, format='json').status_code, 400)

        closed = self.client.post('/api/station/accounting-months/2026-01/', {
            'action': 'close', 'reason': 'Test period verified', 'allow_incomplete': True,
            'idempotency_key': '173d3812-2ab5-42c5-9600-b0e617dea302',
        }, format='json')
        self.assertEqual(closed.status_code, 201, closed.data)
        blocked = self.client.post(path, {
            'effective_from': '2026-01-02', 'name': 'Backdated', 'classification': 'pos_sales',
            'expected_revision': previous['id'], 'reason': 'Backdate request',
        }, format='json')
        self.assertEqual(blocked.status_code, 409, blocked.data)

    def test_tolerance_boundary_and_station_isolation(self):
        fin=self.prepare(); sales=fin.financial_facts.get(classification='gross_cash_sales')
        sales.amount=805895; sales.save()
        url='/api/trading-days/2026-01-01/financial-reconciliation/'
        p=self.client.post(url).data['products'][0]
        self.assertEqual(Decimal(p['expected_shortage']),1000)
        self.assertTrue(p['expected_within_tolerance']); self.assertFalse(p['pump_within_tolerance'])
        from daily_ops.models import Station, User
        other=Station.objects.create(name='Other'); user=User.objects.create_user(username='other_financial',station=other,role='owner')
        self.client.force_authenticate(user)
        self.assertEqual(self.client.get(url).data['status'],'unavailable')
        self.assertEqual(self.client.get(url,{'history':'true'}).data,[])

    def test_opposing_product_discrepancies_are_not_hidden(self):
        from daily_ops.models import PhysicalCalculation, ProductReconciliationSettings
        from daily_ops.services.financial import calculate
        fin = self.prepare()
        physical = PhysicalCalculation.objects.get(station=self.station, current=True)
        pms = physical.payload['products'][0]
        ago = dict(pms, product='AGO')
        physical.payload['products'].append(ago); physical.save(update_fields=['payload'])
        ProductReconciliationSettings.objects.create(station=self.station, product_type='AGO', effective_from='2025-01-01', created_by=self.user)
        for kind, value in [('selling',1290), ('landing',1197)]:
            ProductPrice.objects.create(station=self.station, product_type='AGO', kind=kind, amount=value, effective_from='2025-01-01', created_by=self.user)
        fin.financial_facts.filter(classification='gross_cash_sales').update(amount=805895)
        StageFinancialFact.objects.create(revision=fin,classification='pos_sales',product_type='AGO',amount=807895)
        result=calculate(self.station,self.day.trading_date,self.rev,fin,physical)
        self.assertEqual(Decimal(result['station']['expected_net_discrepancy']),0)
        self.assertEqual(Decimal(result['station']['expected_shortages']),1000)
        self.assertEqual(Decimal(result['station']['expected_excesses']),1000)

    def test_historical_price_correction_invalidates_financial_snapshot(self):
        self.prepare()
        url='/api/trading-days/2026-01-01/financial-reconciliation/'
        prior=self.client.post(url).data
        price=ProductPrice.objects.get(station=self.station,product_type='PMS',kind='selling')
        response=self.client.post('/api/station/prices/', {'product_type':'PMS','kind':'selling','amount':'1300','effective_from':'2025-01-01','expected_revision':price.id,'reason':'Correct verified price'},format='json')
        self.assertEqual(response.status_code,201,response.data)
        self.assertFalse(FinancialCalculation.objects.get(pk=prior['id']).current)
        history=self.client.get(url,{'history':'true'}).data
        self.assertEqual({row['id']:row['current'] for row in history}[prior['id']],False)
        self.assertEqual(len(history),2)
        current=self.client.get(url).data
        self.assertNotEqual(current['id'],prior['id'])
        self.assertEqual(Decimal(current['products'][0]['expected_revenue']),Decimal('625.5')*1300)

    def test_incomplete_legacy_financial_stage_does_not_fabricate_cash(self):
        fin=self.prepare()
        fin.financial_facts.filter(classification='actual_remaining_cash').delete()
        data=self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/').data
        self.assertEqual(data['status'],'partial')
        self.assertIsNone(data['cash']['actual_remaining_cash'])
        self.assertIsNone(data['cash']['cash_discrepancy'])
        self.assertEqual(Decimal(data['station']['accounted_revenue']),800000)

    def test_reasoned_price_correction_preserves_and_invalidates_legacy_result(self):
        from daily_ops.models import DailyEntry, DailyResult
        entry=DailyEntry.objects.create(station=self.station,manager=self.user,entry_date='2026-01-02',status='submitted',submitted_at=timezone.now(),calculation_status='available')
        result=DailyResult.objects.create(daily_entry=entry,pump_volume=25)
        payload={'product_type':'PMS','kind':'selling','amount':'1300','effective_from':'2026-01-01','reason':'Correct verified historical price'}
        response=self.client.post('/api/station/prices/',payload,format='json')
        self.assertEqual(response.status_code,201,response.data)
        entry.refresh_from_db(); self.assertEqual(entry.calculation_status,'unavailable')
        self.assertEqual(DailyResult.objects.get(pk=result.id).pump_volume,25)


from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class FinancialMigrationTests(TransactionTestCase):
    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_existing_facts_evidence_and_physical_payload_survive(self):
        import uuid
        old=[('daily_ops','0035_evidencerecovery')]; new=[('daily_ops','0036_financialfieldversion_and_more')]
        executor=MigrationExecutor(connection); executor.migrate(old); apps=executor.loader.project_state(old).apps
        station=apps.get_model('daily_ops','Station').objects.create(name='Legacy')
        user=apps.get_model('daily_ops','User').objects.create(username='financial-legacy',station_id=station.id)
        day=apps.get_model('daily_ops','TradingDay').objects.create(station_id=station.id,trading_date='2026-01-01')
        rev=apps.get_model('daily_ops','StageRevision').objects.create(day_id=day.id,stage='financial',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now())
        fact=apps.get_model('daily_ops','StageFinancialFact').objects.create(revision_id=rev.id,classification='pos_sales',amount=50)
        evidence=apps.get_model('daily_ops','StageEvidence').objects.create(revision_id=rev.id,financial_fact_id=fact.id,file='old/receipt',uploaded_by_id=user.id,request_key=uuid.uuid4(),sha256='a'*64)
        calc=apps.get_model('daily_ops','PhysicalCalculation').objects.create(station_id=station.id,revision_id=rev.id,trading_date='2026-01-01',calculated_by_id=user.id,status='available',payload={'original':'preserved'})
        executor=MigrationExecutor(connection); executor.migrate(new); apps=executor.loader.project_state(new).apps
        saved=apps.get_model('daily_ops','StageFinancialFact').objects.get(pk=fact.id)
        self.assertEqual(saved.amount,50); self.assertIsNone(saved.field_version_id)
        self.assertEqual(apps.get_model('daily_ops','StageEvidence').objects.get(pk=evidence.id).file.name,'old/receipt')
        self.assertEqual(apps.get_model('daily_ops','PhysicalCalculation').objects.get(pk=calc.id).payload,{'original':'preserved'})
