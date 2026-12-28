from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier, Event
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4
from django.db import close_old_connections, connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient
from daily_ops.models import (BankDeposit, FinancialCalculation, NotificationOutbox, NotificationRecipient,
                              OperationalAlert, Organization, OrganizationMembership, StageRevision,
                              Station, StationAssignment, User, TradingDay, StageFinancialFact,
                              PhysicalCalculation, RecalculationObligation, AccountingMonthEvent,
                              DraftHandover, SecurityEvent)
from daily_ops.api.foundation import lock_authorized_station
from daily_ops.services.access import lock_station_for_actor
from daily_ops.services.recalculation_obligations import record_attempt
from daily_ops.tests.answers import answer


@skipUnless(connection.vendor=='postgresql','Requires PostgreSQL row-lock semantics')
class PostgreSQLWorkflowConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.station=Station.objects.create(name='Concurrent station')
        self.owner=User.objects.create_user(username='workflow-owner',station=self.station,role='owner')
        self.client=APIClient(); self.client.force_authenticate(self.owner)

    def concurrent_posts(self, url, bodies):
        barrier=Barrier(len(bodies))
        def invoke(body):
            close_old_connections()
            client=APIClient(); client.force_authenticate(User.objects.get(pk=self.owner.pk))
            try:
                barrier.wait(timeout=15)
                response = client.post(url, body, format='json')
                return response.status_code, getattr(response, 'data', None)
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=len(bodies)) as pool:
            futures=[pool.submit(invoke,body) for body in bodies]
            return [future.result(timeout=40) for future in futures]

    def test_concurrent_dated_financial_field_updates(self):
        fields = '/api/station/financial-fields/'
        created = self.client.post(fields, {
            'name': 'Provider', 'classification': 'pos_sales', 'effective_from': '2026-01-01',
        }, format='json').data
        path = f'{fields}{created["key"]}/'
        change = {'expected_revision': created['id'], 'reason': 'Change provider configuration',
                  'classification': 'credit_sales', 'effective_from': '2026-12-01'}
        results = self.concurrent_posts(path, [dict(change, name='First'), dict(change, name='Second')])
        self.assertEqual(sorted(status for status, _ in results), [201, 400], results)
        winner = next(data for status, data in results if status == 201)
        self.assertEqual(self.client.get(path, {'trading_date': '2026-11-30'}).data[0]['id'], created['id'])
        self.assertEqual(self.client.get(path, {'trading_date': '2026-12-01'}).data[0]['id'], winner['id'])

    def test_reading_change_and_evidence_are_serialized_in_both_orders(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from daily_ops.models import EquipmentSnapshot, StageEvidence, Tank
        from daily_ops.tests.test_stages_api import PNG

        tank = Tank.objects.create(station=self.station, label='Release tank', product_type='PMS')
        EquipmentSnapshot.objects.create(station=self.station, effective_from='2026-01-01',
                                         recorded_by=self.owner, tank_ids=[tank.id], nozzle_ids=[])

        def ordered(first, second):
            reached = Event()

            def before_lock(request, station):
                reached.set()
                return lock_authorized_station(request, station)

            def invoke():
                api = APIClient()
                api.force_authenticate(self.owner)
                try:
                    return second(api)
                finally:
                    close_old_connections()

            with patch('daily_ops.api.stages.lock_authorized_station', side_effect=before_lock):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    with transaction.atomic():
                        self.station_lock()
                        pending = pool.submit(invoke)
                        self.assertTrue(reached.wait(15))
                        first_result = first(self.client)
                    return first_result, pending.result(timeout=20)

        for day, upload_first in [('2026-01-02', True), ('2026-01-03', False)]:
            with self.subTest(upload_first=upload_first):
                draft = self.client.post(f'/api/trading-days/{day}/operational/draft/', {}, format='json').data
                path = f'/api/stage-revisions/{draft["id"]}/'
                original = self.client.patch(path, {
                    'expected_version': draft['version'], 'readings': [{'tank': tank.id, 'closing': '100'}],
                }, format='json').data
                key = str(uuid4())

                def upload(api, reading=original['readings'][0], key=key):
                    return api.post(path + 'evidence/', {
                        'reading': reading['id'], 'reading_revision': reading['closing_revision'], 'idempotency_key': key,
                        'image': SimpleUploadedFile('meter.png', PNG, content_type='image/png'),
                    }, format='multipart')

                def edit(api):
                    return api.patch(path, {
                        'expected_version': original['version'], 'readings': [{'tank': tank.id, 'closing': '200'}],
                        'confirmed_none': ['deliveries'],
                    }, format='json')

                if upload_first:
                    photo, changed = ordered(upload, edit)
                    self.assertEqual(photo.status_code, 201, photo.data)
                    old_photo = StageEvidence.objects.get(pk=photo.data['id'])
                    self.assertEqual(old_photo.reading_closing, 100)
                    old_photo.file.storage.delete(old_photo.file.name)
                else:
                    changed, photo = ordered(edit, upload)
                    self.assertEqual(photo.status_code, 409, photo.data)
                self.assertEqual(changed.status_code, 200, changed.data)
                reading = changed.data['readings'][0]
                self.assertEqual(reading['closing'], '200.00')
                self.assertEqual(reading['current_evidence'], [])
                self.assertEqual(len(reading['evidence']), int(upload_first))
                self.assertEqual(upload(self.client).status_code, 409)

                def submit(api):
                    return api.post(path + 'submit/', {'expected_version': changed.data['version']}, format='json')

                def retake(api):
                    return upload(api, reading, new_key)

                new_key = str(uuid4())
                if upload_first:
                    failed_submit, fresh = ordered(submit, retake)
                    self.assertEqual(failed_submit.status_code, 400, failed_submit.data)
                    official = submit(self.client)
                else:
                    fresh, official = ordered(retake, submit)
                self.assertEqual(fresh.status_code, 201, fresh.data)
                self.assertEqual(official.status_code, 200, official.data)
                self.assertEqual(official.data['readings'][0]['current_evidence'], [fresh.data['id']])
                if upload_first:
                    self.assertEqual(old_photo.recoveries.get().action, 'historical_missing')
                self.assertEqual(retake(self.client).data, {'id': fresh.data['id'], 'replayed': True})

    def test_duplicate_deposit_key_and_allocation_are_serialized(self):
        body={'idempotency_key':str(uuid4()),'deposit_date':'2026-01-02','amount':'100',
              'allocations':[{'trading_date':'2026-01-01','amount':'100'}]}
        responses=self.concurrent_posts('/api/station/bank-deposits/',[body,body])
        self.assertEqual(sorted(status for status,_ in responses),[200,201],responses)
        self.assertEqual(BankDeposit.objects.count(),1)
        self.assertEqual(BankDeposit.objects.get().allocations.count(),1)

    def test_competing_drafts_and_duplicate_submit(self):
        url='/api/trading-days/2026-01-01/financial/draft/'
        responses=self.concurrent_posts(url,[{},{}])
        self.assertEqual(sorted(status for status,_ in responses),[200,201],responses)
        self.assertEqual(StageRevision.objects.filter(stage='financial',status='draft').count(),1)
        draft=next(data for status,data in responses if status==201)
        facts=[{'classification':'gross_cash_sales','amount':'100'}, {'classification':'actual_remaining_cash','amount':'100'}]
        edited=self.client.patch(f'/api/stage-revisions/{draft["id"]}/',{'expected_version':draft['version'],'financial_facts':facts},format='json')
        self.assertEqual(edited.status_code,200,edited.data)
        edited=answer(self.client,edited.data)
        submit=f'/api/stage-revisions/{draft["id"]}/submit/'
        responses=self.concurrent_posts(submit,[{'expected_version':edited['version']}]*2)
        self.assertEqual(sorted(status for status,_ in responses),[200,200],responses)
        self.assertEqual(StageRevision.objects.filter(stage='financial',status='submitted').count(),1)
        corrections=self.concurrent_posts(url,[{'expected_official_revision':draft['id'],'reason':'First correction'},
                                               {'expected_official_revision':draft['id'],'reason':'Second correction'}])
        self.assertEqual(sorted(status for status,_ in corrections),[201,400],corrections)
        self.assertEqual(StageRevision.objects.filter(stage='financial',status='draft').count(),1)

    def test_concurrent_calculation_and_closure(self):
        draft=self.client.post('/api/trading-days/2026-01-01/financial/draft/',{},format='json').data
        facts=[{'classification':'gross_cash_sales','amount':'100'}, {'classification':'actual_remaining_cash','amount':'100'}]
        edited=self.client.patch(f'/api/stage-revisions/{draft["id"]}/',{'expected_version':draft['version'],'financial_facts':facts},format='json').data
        edited=answer(self.client,edited)
        self.client.post(f'/api/stage-revisions/{draft["id"]}/submit/',{'expected_version':edited['version']},format='json')
        # Submission already calculated the day; set that aside so both requests race to replace it.
        self.assertEqual(FinancialCalculation.objects.filter(current=True).update(current=False),1)
        results=self.concurrent_posts('/api/trading-days/2026-01-01/financial-reconciliation/',[{},{}])
        self.assertEqual(sorted(status for status,_ in results),[200,201],results)
        self.assertEqual(FinancialCalculation.objects.filter(current=True).count(),1)
        close='/api/station/accounting-months/2026-01/'
        bodies=[{'action':'close','reason':'Reviewed','allow_incomplete':True,'idempotency_key':str(uuid4())} for _ in range(2)]
        results=self.concurrent_posts(close,bodies)
        self.assertEqual(sorted(status for status,_ in results),[201,400],results)

    def test_concurrent_alert_refresh_deduplicates_outbox(self):
        NotificationRecipient.objects.create(station=self.station,email='alerts@example.test',active=True,changed_by=self.owner)
        body={'start':'2020-01-01','end':'2020-01-01'}
        result=self.concurrent_posts('/api/station/alerts/',[body,body])
        self.assertEqual(sorted(status for status,_ in result),[200,200],result)
        self.assertEqual(OperationalAlert.objects.filter(kind='missing_submission').count(),2)
        self.assertEqual(NotificationOutbox.objects.count(),2)

    def test_draft_rechecks_station_access_after_concurrent_revocation(self):
        org = Organization.objects.create(name='Concurrent business')
        self.station.organization = org
        self.station.save(update_fields=['organization'])
        manager = User.objects.create_user(username='concurrent-manager', role='manager')
        OrganizationMembership.objects.create(organization=org, user=manager, role='manager')
        assignment = StationAssignment.objects.create(station=self.station, user=manager, role='manager')
        reached_lock = Event()

        def before_lock(request, station):
            reached_lock.set()
            return lock_authorized_station(request, station)

        def attempt_draft():
            client = APIClient()
            client.force_authenticate(User.objects.get(pk=manager.pk))
            try:
                return client.post('/api/trading-days/2026-01-01/financial/draft/', {},
                                   format='json', HTTP_X_STATION_ID=str(self.station.id)).status_code
            finally:
                close_old_connections()

        with patch('daily_ops.api.stages.lock_authorized_station', side_effect=before_lock):
            with ThreadPoolExecutor(max_workers=1) as pool:
                with transaction.atomic():
                    Station.objects.select_for_update(no_key=True).get(pk=self.station.pk)
                    request = pool.submit(attempt_draft)
                    self.assertTrue(reached_lock.wait(15))
                    assignment.active = False
                    assignment.save(update_fields=['active'])
                self.assertEqual(request.result(timeout=20), 404)
        self.assertFalse(StageRevision.objects.exists())

    def managed_owner(self):
        self.station.organization = Organization.objects.create(name='Managed station business')
        self.station.save(update_fields=['organization'])
        OrganizationMembership.objects.create(organization=self.station.organization, user=self.owner, role='owner')
        grant = StationAssignment.objects.create(station=self.station, user=self.owner, role='owner')
        self.owner.refresh_from_db()
        self.client.force_authenticate(self.owner)
        return grant

    def submitted_facts(self):
        day, _ = TradingDay.objects.get_or_create(station=self.station, trading_date=date(2026, 1, 2))
        for stage in ('operational', 'financial'):
            rev = StageRevision.objects.create(day=day, stage=stage, status='submitted', created_by=self.owner,
                                               submitted_by=self.owner, submitted_at=timezone.now())
            if stage == 'financial':
                for kind in ('gross_cash_sales', 'actual_remaining_cash'):
                    StageFinancialFact.objects.create(revision=rev, classification=kind, amount=100)
        return day

    def thread_post(self, path, body):
        try:
            client = APIClient()
            client.force_authenticate(User.objects.get(pk=self.owner.pk))
            return client.post(path, body, format='json').status_code
        finally:
            close_old_connections()

    def station_lock(self):
        Station.objects.select_for_update(no_key=True).get(pk=self.station.pk)

    def test_revocation_first_rejects_calculations_range_and_alert_refresh(self):
        grant = self.managed_owner()
        self.submitted_facts()
        NotificationRecipient.objects.create(station=self.station, email='coverage@example.test', active=True, changed_by=self.owner)
        day = '2026-01-02'
        window = {'start': day, 'end': day}
        paths = (
            (f'/api/trading-days/{day}/physical/', {}, 'services.physical', 'lock_station_for_actor', lock_station_for_actor),
            (f'/api/trading-days/{day}/financial-reconciliation/', {}, 'services.financial', 'lock_station_for_actor', lock_station_for_actor),
            ('/api/station/recalculate/', window, 'services.processing', 'lock_station_for_actor', lock_station_for_actor),
            ('/api/station/alerts/', window, 'services.alerts', 'lock_station_for_actor', lock_station_for_actor),
        )
        for path, body, module, function, lock in paths:
            with self.subTest(path=path):
                grant.active = True
                grant.save(update_fields=['active'])
                waiting = Event()

                def at_boundary(*args, **kwargs):
                    waiting.set()
                    return lock(*args, **kwargs)

                with patch(f'daily_ops.{module}.{function}', side_effect=at_boundary):
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        with transaction.atomic():
                            self.station_lock()
                            pending = pool.submit(self.thread_post, path, body)
                            self.assertTrue(waiting.wait(15))
                            grant.active = False
                            grant.save(update_fields=['active'])
                        self.assertEqual(pending.result(timeout=20), 404)
        for model in (PhysicalCalculation, FinancialCalculation, RecalculationObligation, OperationalAlert, NotificationOutbox):
            self.assertFalse(model.objects.exists(), model.__name__)
        self.assertEqual(SecurityEvent.objects.filter(action='request.end', http_status=404, actor=self.owner).count(), 4)

    def test_authorised_calculations_and_alerts_commit_before_waiting_revocation(self):
        grant = self.managed_owner()
        self.submitted_facts()
        NotificationRecipient.objects.create(station=self.station, email='coverage@example.test', active=True, changed_by=self.owner)
        waiting = Event()

        def revoke():
            try:
                with transaction.atomic():
                    waiting.set()
                    self.station_lock()
                    grant.active = False
                    grant.save(update_fields=['active'])
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                self.station_lock()
                pending = pool.submit(revoke)
                self.assertTrue(waiting.wait(15))
                response = self.client.post('/api/station/recalculate/', {'start': '2026-01-02', 'end': '2026-01-02'}, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                self.assertIn('id', response.data['results'][0]['physical'])
                self.assertIn('id', response.data['results'][0]['financial'])
                response = self.client.post('/api/station/alerts/', {'start': '2026-01-03', 'end': '2026-01-03'}, format='json')
                self.assertEqual(response.status_code, 200)
            pending.result(timeout=20)
        self.assertEqual(PhysicalCalculation.objects.filter(current=True).count(), 1)
        self.assertEqual(FinancialCalculation.objects.filter(current=True).count(), 1)
        self.assertEqual(RecalculationObligation.objects.count(), 2)
        self.assertEqual(NotificationOutbox.objects.filter(alert__trading_date='2026-01-03').count(), 2)
        self.assertFalse(StationAssignment.objects.get(pk=grant.pk).active)

    def test_revocation_between_calculation_failure_and_ledger_write(self):
        grant = self.managed_owner()
        self.submitted_facts()
        failed = Event()
        revoked = Event()

        def before_record(*args, **kwargs):
            failed.set()
            if not revoked.wait(15):
                raise AssertionError('Revocation did not complete.')
            return record_attempt(*args, **kwargs)

        with patch('daily_ops.services.physical.calculate', side_effect=RuntimeError('calculation failed')), \
                patch('daily_ops.services.recalculation_obligations.record_attempt', side_effect=before_record):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.thread_post, '/api/trading-days/2026-01-02/physical/', {})
                try:
                    self.assertTrue(failed.wait(15))
                    with transaction.atomic():
                        self.station_lock()
                        grant.active = False
                        grant.save(update_fields=['active'])
                finally:
                    revoked.set()
                self.assertEqual(pending.result(timeout=20), 404)
        for model in (PhysicalCalculation, RecalculationObligation, OperationalAlert, NotificationOutbox):
            self.assertFalse(model.objects.exists(), model.__name__)

    def test_closure_and_calculation_publication_are_serialized_in_both_orders(self):
        self.submitted_facts()
        financial_path = '/api/trading-days/2026-01-02/financial-reconciliation/'
        month_path = '/api/station/accounting-months/2026-01/'
        bank_path = '/api/trading-days/2026-01-02/bank-reconciliation/'

        def month_body(action):
            return {'action': action, 'reason': 'Period inspection', 'allow_incomplete': True,
                    'idempotency_key': str(uuid4())}

        def ordered_posts(first_path, first_body, second_path, second_body, target, lock):
            waiting = Event()

            def at_boundary(*args, **kwargs):
                waiting.set()
                return lock(*args, **kwargs)

            with patch(target, side_effect=at_boundary):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    with transaction.atomic():
                        self.station_lock()
                        second = pool.submit(self.thread_post, second_path, second_body)
                        self.assertTrue(waiting.wait(15))
                        first = self.client.post(first_path, first_body, format='json')
                        self.assertEqual(first.status_code, 201, first.data)
                    return second.result(timeout=20)

        self.assertEqual(ordered_posts(month_path, month_body('close'), financial_path, {},
                                     'daily_ops.services.financial.lock_station_for_actor', lock_station_for_actor), 409)
        self.assertFalse(FinancialCalculation.objects.exists())
        self.assertIsNone(self.client.get(bank_path).data['expected_deposit'])
        self.assertEqual(self.client.post(month_path, month_body('reopen'), format='json').status_code, 201)
        self.assertEqual(ordered_posts(financial_path, {}, month_path, month_body('close'),
                                     'daily_ops.api.month_closure.lock_authorized_station', lock_authorized_station), 201)
        self.assertEqual(FinancialCalculation.objects.filter(current=True).count(), 1)
        from decimal import Decimal
        self.assertEqual(Decimal(self.client.get(bank_path).data['expected_deposit']), Decimal('100'))
        self.assertEqual(AccountingMonthEvent.objects.latest('id').action, 'close')

    def test_handover_rechecks_secondary_recipient_after_revocation(self):
        self.managed_owner()
        primary = Station.objects.create(name='Manager primary', organization=self.station.organization)
        manager = User.objects.create_user(username='relief', station=primary, role='manager')
        OrganizationMembership.objects.create(organization=self.station.organization, user=manager, role='manager')
        grant = StationAssignment.objects.create(station=self.station, user=manager, role='manager')
        draft = self.client.post('/api/trading-days/2026-01-02/financial/draft/', {}, format='json').data
        path = f'/api/stage-revisions/{draft["id"]}/handover/'
        body = {'manager': manager.id, 'expected_version': draft['version'], 'reason': 'Relief',
                'idempotency_key': str(uuid4())}
        waiting = Event()

        def at_boundary(*args, **kwargs):
            waiting.set()
            return lock_authorized_station(*args, **kwargs)

        with patch('daily_ops.api.stages.lock_authorized_station', side_effect=at_boundary):
            with ThreadPoolExecutor(max_workers=1) as pool:
                with transaction.atomic():
                    self.station_lock()
                    pending = pool.submit(self.thread_post, path, body)
                    self.assertTrue(waiting.wait(15))
                    grant.active = False
                    grant.save(update_fields=['active'])
                self.assertEqual(pending.result(timeout=20), 400)
        self.assertFalse(DraftHandover.objects.exists())
        self.assertEqual(StageRevision.objects.get(pk=draft['id']).version, draft['version'])
