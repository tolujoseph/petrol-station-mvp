from uuid import uuid4
from django.test import TestCase
from rest_framework.exceptions import APIException
from daily_ops.models import AccountingMonthEvent, Station, User
from daily_ops.services.stages import invalidate_after_revision
from daily_ops.tests import test_financial_reconciliation
from daily_ops.tests.answers import answer


class MonthClosureTests(TestCase):
    setUp=test_financial_reconciliation.FinancialReconciliationTests.setUp
    prepare=test_financial_reconciliation.FinancialReconciliationTests.prepare
    endpoint='/api/station/accounting-months/2026-01/'

    def event(self, action='close', **kwargs):
        return {'action':action,'reason':'Owner reviewed period','idempotency_key':str(uuid4()), **kwargs}

    def test_close_reopen_guards_existing_drafts_config_and_bank(self):
        fin=self.prepare()
        draft=self.client.post('/api/trading-days/2026-01-01/financial/draft/',{'reason':'Corrected fact','expected_official_revision':fin.id},format='json')
        self.assertEqual(draft.status_code,201,draft.data)
        answered=answer(self.client,draft.data)
        bank={'idempotency_key':str(uuid4()),'deposit_date':'2026-01-02','amount':'100','allocations':[{'trading_date':'2026-01-01','amount':'100'}]}
        deposit=self.client.post('/api/station/bank-deposits/',bank,format='json')
        self.assertEqual(deposit.status_code,201,deposit.data)
        inspection=self.client.get(self.endpoint)
        self.assertFalse(inspection.data['closed']); self.assertTrue(inspection.data['inspection']['outstanding_submissions'])
        unconfirmed=self.client.post(self.endpoint,self.event(),format='json')
        self.assertEqual(unconfirmed.status_code,400)
        request=self.event(allow_incomplete=True)
        closed=self.client.post(self.endpoint,request,format='json')
        self.assertEqual(closed.status_code,201,closed.data)
        self.assertEqual(self.client.post(self.endpoint,request,format='json').status_code,200)
        self.assertTrue(self.client.get(self.endpoint).data['closed'])
        replay=self.client.post('/api/trading-days/2026-01-01/financial/draft/',{'reason':'Corrected fact','expected_official_revision':fin.id},format='json')
        self.assertEqual(replay.status_code,200)
        self.assertEqual(replay.data['id'],draft.data['id'])
        self.assertEqual(self.client.post(f'/api/stage-revisions/{draft.data["id"]}/submit/',{'expected_version':answered['version']},format='json').status_code,409)
        self.assertEqual(self.client.post('/api/trading-days/2026-01-01/operational/draft/',{'reason':'correction','expected_official_revision':self.rev.id},format='json').status_code,409)
        changed=dict(bank,idempotency_key=str(uuid4()),supersedes=deposit.data['id'],reason='Correction')
        self.assertEqual(self.client.post('/api/station/bank-deposits/',changed,format='json').status_code,409)
        price={'product_type':'PMS','kind':'selling','amount':'1300','effective_from':'2026-01-01','reason':'Correction'}
        self.assertEqual(self.client.post('/api/station/prices/',price,format='json').status_code,409)
        with self.assertRaises(APIException): invalidate_after_revision(fin)
        self.assertEqual(AccountingMonthEvent.objects.count(),1)
        reopened=self.client.post(self.endpoint,self.event('reopen'),format='json')
        self.assertEqual(reopened.status_code,201,reopened.data)
        submitted=self.client.post(f'/api/stage-revisions/{draft.data["id"]}/submit/',{'expected_version':answered['version']},format='json')
        self.assertEqual(submitted.status_code,200,submitted.data)
        self.assertEqual(AccountingMonthEvent.objects.count(),2)

    def test_owner_station_isolation_and_past_changes_with_later_closed_month(self):
        manager=User.objects.create_user(username='close-manager',station=self.station,role='manager')
        self.client.force_authenticate(manager)
        self.assertEqual(self.client.get(self.endpoint).status_code,404)
        self.assertEqual(self.client.post(self.endpoint,self.event(allow_incomplete=True),format='json').status_code,404)
        foreign=Station.objects.create(name='Other closure station')
        owner=User.objects.create_user(username='other-close-owner',station=foreign,role='owner')
        self.client.force_authenticate(owner)
        self.assertEqual(self.client.post(self.endpoint,self.event(allow_incomplete=True),format='json').status_code,201)
        self.client.force_authenticate(self.user)
        self.assertFalse(self.client.get(self.endpoint).data['closed'])
        self.assertEqual(self.client.post(self.endpoint,self.event(allow_incomplete=True),format='json').status_code,201)
        earlier={'product_type':'PMS','kind':'selling','amount':'900','effective_from':'2025-12-01','reason':'Backdated revision'}
        self.assertEqual(self.client.post('/api/station/prices/',earlier,format='json').status_code,409)

    def test_attestations_and_ambiguity_resolution_cannot_bypass_closure(self):
        fin=self.prepare()
        self.assertEqual(self.client.post(self.endpoint,self.event(allow_incomplete=True),format='json').status_code,201)
        capacity={'trading_date':'2026-01-01','capacity':'1500','reason':'Review'}
        threshold={'trading_date':'2026-01-01','threshold':'500','reason':'Review'}
        self.assertEqual(self.client.post(f'/api/station/equipment/tanks/{self.tank.id}/capacity-attestations/',capacity,format='json').status_code,409)
        self.assertEqual(self.client.post(f'/api/station/equipment/tanks/{self.tank.id}/threshold-attestations/',threshold,format='json').status_code,409)
        resolution={'expected_revision':fin.id,'idempotency_key':str(uuid4()),'reason':'Review',
                    'decisions':[{'fact_id':1,'decision':'duplicate','reason':'Duplicate'}]}
        self.assertEqual(self.client.post('/api/trading-days/2026-01-01/financial-ambiguity-resolutions/',resolution,format='json').status_code,409)
        calendar={'effective_from':'2025-12-01','working_weekdays':[0,1,2,3,4],'reason':'Correction'}
        self.assertEqual(self.client.post('/api/station/banking-calendar/',calendar,format='json').status_code,409)

    def test_incomplete_close_freezes_calculations_obligations_and_bank_until_reopened(self):
        from datetime import date
        from decimal import Decimal
        from daily_ops.models import FinancialCalculation, PhysicalCalculation, RecalculationObligation
        from daily_ops.services.financial import calculate_day

        self.day.trading_date = date(2026, 1, 2)
        self.day.save(update_fields=['trading_date'])
        fin = self.prepare()
        prior = PhysicalCalculation.objects.get(station=self.station)
        invalidate_after_revision(self.rev)
        base = '/api/trading-days/2026-01-02/'
        bank = base + 'bank-reconciliation/'
        reviewed = self.client.get(bank).data
        self.assertIsNone(reviewed['expected_deposit'])
        ledger = self.client.get('/api/station/recalculate/').data
        self.assertEqual(self.client.post(self.endpoint, self.event(allow_incomplete=True), format='json').status_code, 201)
        close_event = AccountingMonthEvent.objects.get()
        inspection = close_event.conditions
        for route in ('physical/', 'financial-reconciliation/', 'bank-reconciliation/'):
            self.assertEqual(self.client.post(base + route).status_code, 409)
        self.assertEqual(self.client.post(bank + 'verify/', {
            'reason': 'Reviewed', 'observation_version': reviewed['observation_version'],
        }, format='json').status_code, 409)
        with self.assertRaises(APIException) as rejected:
            calculate_day(self.station, self.day.trading_date, self.user)
        self.assertEqual(rejected.exception.status_code, 409)
        self.assertFalse(FinancialCalculation.objects.exists())
        self.assertEqual(self.client.get(base + 'physical/?history=true').data[0]['id'], prior.id)
        self.assertEqual(self.client.get(bank).data['observation_version'], reviewed['observation_version'])
        self.assertIsNone(self.client.get(bank).data['expected_deposit'])

        open_day = type(self.day).objects.create(station=self.station, trading_date='2026-02-01')
        type(fin).objects.create(day=open_day, stage='financial', status='submitted', created_by=self.user,
                                 submitted_by=self.user, submitted_at=fin.submitted_at)
        retry = self.client.post('/api/station/recalculate/', {'start': '2026-01-02', 'end': '2026-02-01'}, format='json')
        self.assertEqual(retry.status_code, 200, retry.data)
        self.assertEqual(retry.data['results'][0]['physical']['status'], 'blocked_closed_period')
        self.assertEqual(retry.data['results'][0]['financial']['status'], 'blocked_closed_period')
        self.assertIn('id', retry.data['results'][-1]['financial'])
        self.assertCountEqual(RecalculationObligation.objects.filter(trading_date=self.day.trading_date)
                              .values_list('stage', 'attempts', 'status'),
                         [(row['stage'], row['attempts'], row['status']) for row in ledger])
        self.assertTrue(all(row['period_closed'] for row in self.client.get('/api/station/recalculate/').data
                            if row['trading_date'] == self.day.trading_date))
        close_event.refresh_from_db()
        self.assertEqual(close_event.conditions, inspection)

        self.assertEqual(self.client.post(self.endpoint, self.event('reopen'), format='json').status_code, 201)
        self.assertEqual(self.client.post(base + 'physical/').status_code, 201)
        self.assertEqual(self.client.post(base + 'financial-reconciliation/').status_code, 201)
        self.assertEqual(Decimal(self.client.get(bank).data['expected_deposit']), Decimal('781500'))
        self.assertEqual(self.client.post(bank).status_code, 201)
