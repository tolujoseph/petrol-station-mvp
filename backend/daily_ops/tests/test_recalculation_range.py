from unittest.mock import patch
from django.test import TestCase, TransactionTestCase
from daily_ops.models import User, StageRevision
from daily_ops.tests import test_financial_reconciliation


class RecalculationRangeTests(TestCase):
    setUp=test_financial_reconciliation.FinancialReconciliationTests.setUp
    prepare=test_financial_reconciliation.FinancialReconciliationTests.prepare

    def test_dependency_order_failure_retry_missing_date_and_scope(self):
        fin=self.prepare()
        url='/api/station/recalculate/'
        request={'start':'2026-01-01','end':'2026-01-02'}
        with patch('daily_ops.services.physical._calculate_day',side_effect=RuntimeError('test failure')):
            failed=self.client.post(url,request,format='json')
        self.assertEqual(failed.status_code,200)
        self.assertEqual(failed.data['results'][0]['physical']['status'],'failed')
        self.assertEqual(failed.data['results'][0]['financial']['status'],'unavailable')
        self.assertTrue(StageRevision.objects.filter(pk=fin.id,status='submitted').exists())
        success=self.client.post(url,request,format='json')
        self.assertIn(success.data['results'][0]['physical']['status'],('available','incomplete'))
        self.assertIn(success.data['results'][0]['financial']['status'],('available','partial'))
        self.assertEqual(success.data['results'][1]['physical']['status'],'unavailable')
        again=self.client.post(url,request,format='json')
        self.assertEqual(again.data['results'][0]['financial']['id'],success.data['results'][0]['financial']['id'])
        obligations=self.client.get(url).data
        self.assertEqual(len(obligations),2)
        self.assertEqual({row['stage']:row['attempts'] for row in obligations},{'physical':4, 'financial':2})
        manager=User.objects.create_user(username='recalculate-manager',station=self.station,role='manager')
        self.client.force_authenticate(manager)
        self.assertEqual(self.client.post(url,request,format='json').status_code,404)

    def test_invalidation_and_individual_calculation_share_obligation(self):
        from daily_ops.models import RecalculationObligation
        from daily_ops.services.financial import invalidate
        self.prepare()
        calc_url='/api/trading-days/2026-01-01/financial-reconciliation/'
        first=self.client.post(calc_url)
        self.assertEqual(first.status_code,201)
        invalidate(self.station,self.day.trading_date,'Price corrected')
        obligation=RecalculationObligation.objects.get(station=self.station,trading_date=self.day.trading_date,stage='financial')
        self.assertEqual(obligation.status,'pending'); self.assertIsNone(obligation.result_id)
        with patch('daily_ops.services.financial.calculate',side_effect=RuntimeError('temporary')):
            with self.assertRaises(RuntimeError): self.client.post(calc_url)
        obligation.refresh_from_db(); self.assertEqual(obligation.status,'failed')
        self.assertTrue(StageRevision.objects.filter(day=self.day,stage='financial',status='submitted').exists())
        second=self.client.post(calc_url); self.assertEqual(second.status_code,201)
        obligation.refresh_from_db(); self.assertEqual(obligation.result_id,second.data['id'])
        self.assertEqual(obligation.status,second.data['status'])
        self.assertNotEqual(first.data['id'],second.data['id'])


class ObligationBackfillTests(TransactionTestCase):
    def tearDown(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        executor=MigrationExecutor(connection); executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_missing_historical_result_creates_obligations_without_rewriting_facts(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        from django.utils import timezone
        old=[('daily_ops','0052_bankdeposit_voided')]
        new=[('daily_ops','0053_backfill_recalculation_obligations')]
        executor=MigrationExecutor(connection); executor.migrate(old); apps=executor.loader.project_state(old).apps
        station=apps.get_model('daily_ops','Station').objects.create(name='Backfill station')
        user=apps.get_model('daily_ops','User').objects.create(username='obligation-backfill',station_id=station.id,role='owner')
        day=apps.get_model('daily_ops','TradingDay').objects.create(station_id=station.id,trading_date='2026-01-01')
        revision=apps.get_model('daily_ops','StageRevision').objects.create(day_id=day.id,stage='operational',status='submitted',created_by_id=user.id,submitted_by_id=user.id,submitted_at=timezone.now(),notes='immutable source')
        executor=MigrationExecutor(connection); executor.migrate(new); apps=executor.loader.project_state(new).apps
        saved=apps.get_model('daily_ops','StageRevision').objects.get(pk=revision.id)
        self.assertEqual(saved.notes,'immutable source'); self.assertEqual(saved.status,'submitted')
        obligations=apps.get_model('daily_ops','RecalculationObligation').objects.filter(station_id=station.id)
        self.assertEqual(set(obligations.values_list('stage','status')),{('physical','pending'),('financial','pending')})
