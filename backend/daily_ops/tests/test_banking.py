from decimal import Decimal
from uuid import uuid4
from django.test import TestCase
from daily_ops.models import BankDeposit, Station, User
from daily_ops.tests import test_financial_reconciliation


class BankingTests(TestCase):
    setUp = test_financial_reconciliation.FinancialReconciliationTests.setUp
    prepare = test_financial_reconciliation.FinancialReconciliationTests.prepare
    endpoint = '/api/station/bank-deposits/'

    def payload(self):
        return {'idempotency_key': str(uuid4()), 'deposit_date': '2026-02-02', 'amount': '1000',
                'reference': 'cash-1', 'allocations': [{'trading_date': '2026-01-01', 'amount': '600'},
                                                       {'trading_date': '2026-01-31', 'amount': '400'}]}

    def test_idempotency_corrections_and_station_isolation(self):
        data = self.payload(); created = self.client.post(self.endpoint, data, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        replay = self.client.post(self.endpoint, data, format='json')
        self.assertEqual(replay.status_code, 200); self.assertTrue(replay.data['replayed'])
        altered = dict(data, amount='1100'); self.assertEqual(self.client.post(self.endpoint, altered, format='json').status_code, 400)
        other = Station.objects.create(name='Other'); user = User.objects.create_user(username='other-bank', station=other, role='manager')
        self.client.force_authenticate(user)
        self.assertEqual(self.client.get(self.endpoint + str(created.data['id']) + '/').status_code, 404)
        self.client.force_authenticate(self.user)
        correction = dict(data, idempotency_key=str(uuid4()), supersedes=created.data['id'], reason='Corrected amount', amount='1200')
        fixed = self.client.post(self.endpoint, correction, format='json'); self.assertEqual(fixed.status_code, 201, fixed.data)
        self.assertEqual(BankDeposit.objects.filter(current=True).count(), 1)
        self.assertEqual(self.client.post(self.endpoint, dict(correction, idempotency_key=str(uuid4())), format='json').status_code, 400)
        self.assertEqual(self.client.get(self.endpoint + str(created.data['id']) + '/').data['amount'], '1000.00')

    def test_allocation_limit_and_expected_cash_dependency(self):
        data = self.payload(); data['amount'] = '999'
        self.assertEqual(self.client.post(self.endpoint, data, format='json').status_code, 400)
        self.assertEqual(BankDeposit.objects.count(), 0)
        self.prepare(); self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/')
        self.assertEqual(self.client.post(self.endpoint, self.payload(), format='json').status_code, 201)
        result = self.client.get('/api/trading-days/2026-01-01/bank-reconciliation/').data
        self.assertEqual(Decimal(result['expected_deposit']), Decimal('781500'))
        self.assertEqual(Decimal(result['allocated_deposits']), Decimal('600'))
        self.assertEqual(Decimal(result['outstanding']), Decimal('780900'))
        missing = self.client.get('/api/trading-days/2026-01-31/bank-reconciliation/').data
        self.assertIsNone(missing['expected_deposit']); self.assertIsNone(missing['outstanding'])

    def test_duplicate_reference_and_failed_correction_are_atomic(self):
        one=self.client.post(self.endpoint, self.payload(), format='json')
        second_data=self.payload(); second_data['reference']='cash-2'
        two=self.client.post(self.endpoint, second_data, format='json')
        self.assertEqual(two.status_code, 201)
        correction=dict(second_data, idempotency_key=str(uuid4()), supersedes=two.data['id'], reason='Mistaken reference', reference='cash-1')
        self.assertEqual(self.client.post(self.endpoint, correction, format='json').status_code, 400)
        self.assertTrue(BankDeposit.objects.get(pk=two.data['id']).current)
        self.assertEqual(BankDeposit.objects.filter(current=True).count(), 2)
        self.assertEqual(one.status_code, 201)

    def test_calendar_and_verification_are_station_scoped_and_versioned(self):
        self.prepare(); self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/')
        calendar=self.client.post('/api/station/banking-calendar/', {'effective_from':'2025-01-01', 'working_weekdays':[0,1,2,3,4], 'excluded_dates':['2026-01-02'], 'reason':'Station calendar'}, format='json')
        self.assertEqual(calendar.status_code,201,calendar.data)
        url='/api/trading-days/2026-01-01/bank-reconciliation/'
        self.assertEqual(self.client.get(url).data['due_date'],'2026-01-05')
        body = {'reason': 'Bank statement reviewed',
                'observation_version': self.client.get(url).data['observation_version']}
        verify = self.client.post(url + 'verify/', body, format='json')
        self.assertEqual(verify.status_code,201,verify.data)
        self.assertEqual(self.client.post(url + 'verify/', body, format='json').status_code, 200)
        self.assertIsNotNone(self.client.get(url).data['verification'])
        self.assertEqual(self.client.post(self.endpoint,self.payload(),format='json').status_code,201)
        self.assertIsNone(self.client.get(url).data['verification'])
        self.assertEqual(self.client.post(url + 'verify/', body, format='json').status_code, 409)
        self.assertIsNone(self.client.get(url).data['verification'])
        manager=User.objects.create_user(username='calendar-manager', station=self.station, role='manager')
        self.client.force_authenticate(manager)
        self.assertEqual(self.client.post(url+'verify/', {'reason':'attempt'},format='json').status_code,404)
        self.assertEqual(self.client.post('/api/station/banking-calendar/', {'effective_from':'2025-01-01','working_weekdays':[0],'reason':'attempt'},format='json').status_code,404)

    def test_calendar_retry_and_stale_correction(self):
        url='/api/station/banking-calendar/'
        body={'effective_from':'2026-01-01','working_weekdays':[0,1,2,3,4],'reason':'Original'}
        created=self.client.post(url,body,format='json')
        self.assertEqual(created.status_code,201)
        self.assertEqual(self.client.post(url,body,format='json').status_code,200)
        change=dict(body,reason='Correction',working_weekdays=[0,1,2,3,4,5])
        self.assertEqual(self.client.post(url,change,format='json').status_code,400)
        change['expected_revision']=created.data['id']
        self.assertEqual(self.client.post(url,change,format='json').status_code,201)
        self.assertEqual(self.client.post(url,dict(body,reason='stale',expected_revision=created.data['id']),format='json').status_code,400)

    def test_result_history_retains_old_inputs_and_retry(self):
        self.prepare(); self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/')
        url='/api/trading-days/2026-01-01/bank-reconciliation/'
        first=self.client.post(url); self.assertEqual(first.status_code,201)
        self.assertEqual(self.client.post(url).data['id'],first.data['id'])
        self.client.post(self.endpoint,self.payload(),format='json')
        self.assertIsNone(self.client.get(url).data['result_version'])
        second=self.client.post(url); self.assertEqual(second.status_code,201)
        history=self.client.get(url+'?history=true').data
        self.assertEqual(len(history),2)
        self.assertTrue(history[0]['current']); self.assertFalse(history[1]['current'])
        self.assertNotEqual(history[0]['result']['allocated_deposits'],history[1]['result']['allocated_deposits'])

    def test_obligations_show_missing_days_and_reject_stale_financial_sources(self):
        from daily_ops.models import FinancialCalculation
        self.prepare(); calc=self.client.post('/api/trading-days/2026-01-01/financial-reconciliation/').data
        url='/api/station/banking-obligations/?start=2026-01-01&end=2026-01-02'
        report=self.client.get(url)
        self.assertEqual(report.status_code,200)
        self.assertEqual(len(report.data['results']),2)
        self.assertIsNone(report.data['results'][1]['expected_deposit'])
        FinancialCalculation.objects.filter(pk=calc['id']).update(financial_revision=None)
        stale=self.client.get('/api/trading-days/2026-01-01/bank-reconciliation/').data
        self.assertEqual(stale['status'],'unavailable'); self.assertIsNone(stale['expected_deposit'])

    def test_void_preserves_original_and_removes_allocation_from_current_total(self):
        data=self.payload(); first=self.client.post(self.endpoint,data,format='json')
        before=self.client.get('/api/trading-days/2026-01-01/bank-reconciliation/').data
        self.assertEqual(Decimal(before['allocated_deposits']),600)
        void=dict(data,idempotency_key=str(uuid4()),supersedes=first.data['id'],reason='Duplicate bank record',voided=True,allocations=[])
        result=self.client.post(self.endpoint,void,format='json')
        self.assertEqual(result.status_code,201,result.data)
        self.assertTrue(result.data['voided'])
        after=self.client.get('/api/trading-days/2026-01-01/bank-reconciliation/').data
        self.assertEqual(Decimal(after['allocated_deposits']),0)
        self.assertEqual(self.client.get(self.endpoint+str(first.data['id'])+'/').data['allocations'][0]['amount'],'600.00')
        self.assertEqual(self.client.post(self.endpoint,void,format='json').status_code,200)
