from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO
from tempfile import TemporaryDirectory
from unittest.mock import patch
from unittest import skipUnless
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from PIL import Image
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.contrib import admin
from django.db import IntegrityError, connection, close_old_connections
from django.test import TestCase, RequestFactory, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from daily_ops.models import (DailyEntry, DailyResult, ProductPrice, ProductSettings, Pump,
                              PumpReadingEvidence, ReconciliationSettings, Station, Tank, User)
from daily_ops.services.calculations import get_product_settings


class RemediationTests(TestCase):
    def setUp(self):
        self.station = Station.objects.create(name='A')
        self.other = Station.objects.create(name='B')
        self.manager = User.objects.create_user(username='m', station=self.station, role='manager')
        self.owner = User.objects.create_user(username='o', station=self.station, role='owner')
        self.foreign_owner = User.objects.create_user(username='foreign', station=self.other, role='owner')
        self.pump = Pump.objects.create(station=self.station, label='P', product_type='PMS')
        self.tank = Tank.objects.create(station=self.station, label='T', product_type='PMS')
        self.client = APIClient()
        self.client.force_authenticate(self.manager)
        ReconciliationSettings.objects.create(station=self.station, effective_from='2026-01-01')
        ProductSettings.objects.create(station=self.station, product_type='PMS', selling_price='10', landing_cost='5', effective_from='2026-01-01')

    def draft(self, day, pump='100', tank='1000'):
        response = self.client.post('/api/daily-entries/', {'entry_date':day, 'pump_readings':[{'pump':self.pump.id, 'closing_reading':pump}], 'tank_readings':[{'tank':self.tank.id, 'closing_reading':tank}], 'financial_transactions':[{'product_type':'PMS','transaction_type':'POS','amount':'100'}]}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def test_first_day_submission_preserves_facts_evidence_and_next_day_progress(self):
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            draft = self.draft('2026-02-01')
            image = BytesIO(); Image.new('RGB', (1, 1)).save(image, format='PNG'); image.seek(0)
            uploaded = self.client.post(f"/api/readings/pumps/{draft['pump_reading_ids'][0]}/evidence/", {'images':[SimpleUploadedFile('meter.png', image.read(), content_type='image/png')]}, format='multipart')
            self.assertEqual(uploaded.status_code, 201)
            with self.assertLogs('daily_ops.api.views', level='ERROR'):
                first = self.client.post(f"/api/daily-entries/{draft['id']}/finalise/", {}, format='json')
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.data['calculation_status'], 'unavailable')
            self.assertEqual(DailyResult.objects.count(), 0)
            entry = DailyEntry.objects.get(pk=draft['id'])
            self.assertEqual(entry.status, 'submitted')
            self.assertEqual(entry.financial_transactions.get().amount, Decimal('100'))
            evidence = PumpReadingEvidence.objects.get()
            self.assertTrue(evidence.image.storage.exists(evidence.image.name))
            repeat = self.client.post(f"/api/daily-entries/{entry.id}/finalise/", {}, format='json')
            self.assertEqual(repeat.data['calculation_status'], 'unavailable')
            self.client.force_authenticate(self.owner)
            detail = self.client.get(f'/api/daily-entries/{entry.id}/')
            self.assertEqual(detail.status_code, 200)
            self.assertEqual(detail.data['pump_readings'][0]['evidence'][0]['id'], evidence.id)
            photo = self.client.get(f'/api/evidence/pump/{evidence.id}/image/')
            self.assertEqual(photo.status_code, 200)
            photo.close()
            self.assertEqual(self.client.get('/api/reports/daily-results/').data['results'], [])
            self.client.force_authenticate(self.foreign_owner)
            self.assertEqual(self.client.get(f'/api/daily-entries/{entry.id}/').status_code, 404)
            self.assertEqual(self.client.get(f'/api/evidence/pump/{evidence.id}/image/').status_code, 404)
            self.client.force_authenticate(self.manager)
            second = self.draft('2026-02-02', pump='110', tank='990')
            submitted = self.client.post(f"/api/daily-entries/{second['id']}/finalise/", {}, format='json')
            self.assertEqual(submitted.data['calculation_status'], 'available', submitted.data)
            self.assertEqual(DailyResult.objects.get(daily_entry_id=second['id']).pump_volume, Decimal('10'))
            self.client.force_authenticate(self.owner)
            report = self.client.get('/api/reports/daily-results/')
            self.assertEqual(len(report.data['results']), 1)
            self.assertEqual(report.data['results'][0]['entry_date'], '2026-02-02')

    def test_calculation_write_failure_rolls_back_result_and_owner_can_retry(self):
        previous = self.draft('2026-02-01')
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            self.client.post(f"/api/daily-entries/{previous['id']}/finalise/", {}, format='json')
        draft = self.draft('2026-02-02', pump='110', tank='990')
        def fail_after_write(entry, simulation):
            DailyResult.objects.create(daily_entry=entry)
            raise IntegrityError('simulated failure after insert')
        with patch('daily_ops.api.views.save_daily_result', side_effect=fail_after_write), self.assertLogs('daily_ops.api.views', level='ERROR'):
            response = self.client.post(f"/api/daily-entries/{draft['id']}/finalise/", {}, format='json')
        self.assertEqual(response.data['calculation_status'], 'unavailable')
        self.assertFalse(DailyResult.objects.filter(daily_entry_id=draft['id']).exists())
        self.assertEqual(DailyEntry.objects.get(pk=draft['id']).financial_transactions.count(), 1)
        self.assertEqual(self.client.post(f"/api/daily-entries/{draft['id']}/retry-calculation/", {}, format='json').status_code, 404)
        self.client.force_authenticate(self.foreign_owner)
        self.assertEqual(self.client.post(f"/api/daily-entries/{draft['id']}/retry-calculation/", {}, format='json').status_code, 404)
        self.client.force_authenticate(self.owner)
        retry = self.client.post(f"/api/daily-entries/{draft['id']}/retry-calculation/", {}, format='json')
        self.assertEqual(retry.data['calculation_status'], 'available')
        self.assertEqual(self.client.post(f"/api/daily-entries/{draft['id']}/retry-calculation/", {}, format='json').data['calculation_status'], 'available')
        self.assertEqual(DailyResult.objects.filter(daily_entry_id=draft['id']).count(), 1)

    def test_missing_price_preserves_submission_for_later_recovery(self):
        previous = self.draft('2026-02-01')
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            self.client.post(f"/api/daily-entries/{previous['id']}/finalise/", {}, format='json')
        ProductSettings.objects.all().delete()
        draft = self.draft('2026-02-02', pump='110', tank='990')
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            result = self.client.post(f"/api/daily-entries/{draft['id']}/finalise/", {}, format='json')
        self.assertEqual(result.data['calculation_status'], 'unavailable')
        self.assertIn('No product settings', result.data['calculation_reason'])
        self.assertTrue(DailyEntry.objects.filter(pk=draft['id'], status='submitted').exists())
        self.client.force_authenticate(self.owner)
        setup = self.client.post('/api/station/settings/products/', {'product_type':'PMS', 'selling_price':'10', 'landing_cost':'5', 'effective_from':'2026-01-01'}, format='json')
        self.assertEqual(setup.status_code, 201, setup.data)
        recovered = self.client.post(f"/api/daily-entries/{draft['id']}/retry-calculation/", {}, format='json')
        self.assertEqual(recovered.data['calculation_status'], 'available')

    def test_negative_movement_preserves_facts_without_reporting_profit(self):
        previous = self.draft('2026-02-01')
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            self.client.post(f"/api/daily-entries/{previous['id']}/finalise/", {}, format='json')
        current = self.draft('2026-02-02', pump='90', tank='990')
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            response = self.client.post(f"/api/daily-entries/{current['id']}/finalise/", {}, format='json')
        self.assertEqual(response.data['calculation_status'], 'unavailable')
        self.assertIn('Negative pump movement', response.data['calculation_reason'])
        self.assertEqual(DailyEntry.objects.get(pk=current['id']).pump_readings.get().closing_reading, Decimal('90'))
        self.assertFalse(DailyResult.objects.filter(daily_entry_id=current['id']).exists())

    def test_unavailable_latest_revision_does_not_show_older_result(self):
        baseline = self.draft('2026-02-01')
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            self.client.post(f"/api/daily-entries/{baseline['id']}/finalise/", {}, format='json')
        original = self.draft('2026-02-02', pump='110', tank='990')
        self.client.post(f"/api/daily-entries/{original['id']}/finalise/", {}, format='json')
        self.assertTrue(DailyResult.objects.filter(daily_entry_id=original['id']).exists())
        newer = self.draft('2026-02-02', pump='90', tank='990')
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            response = self.client.post(f"/api/daily-entries/{newer['id']}/finalise/", {}, format='json')
        self.assertEqual(response.data['calculation_status'], 'unavailable')
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get('/api/reports/daily-results/').data['results'], [])
        self.assertTrue(DailyResult.objects.filter(daily_entry_id=original['id']).exists())

    def test_independent_selling_price_uses_legacy_landing_and_legacy_api_agrees(self):
        self.client.force_authenticate(self.manager)
        with patch('daily_ops.api.foundation.timezone.localdate', return_value=date(2026, 2, 1)):
            response = self.client.post('/api/station/prices/', {'product_type':'PMS','kind':'selling','amount':'12','effective_from':'2026-02-01'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        effective = get_product_settings(self.station, 'PMS', date(2026,2,1))
        self.assertEqual((effective.selling_price, effective.landing_cost), (Decimal('12'), Decimal('5')))
        legacy = self.client.get('/api/station/settings/products/').data
        self.assertEqual((legacy[0]['selling_price'], legacy[0]['landing_cost']), ('12.00', '5.00'))
        resolved = self.client.get('/api/station/prices/', {'product_type':'PMS', 'date':'2026-02-01', 'resolved':'true'}).data
        self.assertEqual((resolved['selling']['amount'], resolved['landing']['amount']), ('12.00', '5.00'))
        self.assertEqual(self.client.get('/api/station/settings/products/?history=raw').data[0]['selling_price'], '10.00')

    def test_invalid_legacy_price_remains_unavailable_until_corrected(self):
        ProductSettings.objects.create(station=self.station, product_type='AGO', selling_price='-1', landing_cost='8', effective_from='2026-01-01')
        self.assertIsNone(get_product_settings(self.station, 'AGO', date(2026,2,1)))
        self.client.force_authenticate(self.owner)
        rows = self.client.get('/api/station/settings/products/').data
        row = next(r for r in rows if r['product_type'] == 'AGO')
        self.assertIsNone(row['selling_price']); self.assertTrue(row['invalid_legacy'])
        resolved = self.client.get('/api/station/prices/', {'product_type':'AGO', 'date':'2026-02-01', 'resolved':'true'}).data
        self.assertIsNone(resolved['selling']['amount'])
        self.assertTrue(resolved['selling']['invalid_legacy'])
        response = self.client.post('/api/station/prices/', {'product_type':'AGO','kind':'selling','amount':'12','effective_from':'2026-01-01'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(get_product_settings(self.station,'AGO',date(2026,2,1)).landing_cost, Decimal('8'))
        self.assertEqual(ProductSettings.objects.get(product_type='AGO').selling_price, Decimal('-1'))

    def test_legacy_preflight_lists_incompatible_rows_without_changes(self):
        row = ProductSettings.objects.create(station=self.station, product_type='AGO', selling_price='-1', landing_cost='8', effective_from='2026-01-01')
        output = StringIO()
        call_command('audit_legacy_prices', stdout=output)
        self.assertIn(f'station_id={self.station.id} product=AGO', output.getvalue())
        self.assertIn('Rows requiring review: 1', output.getvalue())
        row.refresh_from_db()
        self.assertEqual(row.selling_price, Decimal('-1'))

    def test_same_day_mapping_history_and_foreign_access(self):
        second = Tank.objects.create(station=self.station, label='T2', product_type='PMS')
        third = Tank.objects.create(station=self.station, label='T3', product_type='PMS')
        self.client.force_authenticate(self.owner)
        with patch('daily_ops.api.foundation.timezone.localdate', return_value=date(2026,2,1)):
            created = self.client.post('/api/station/equipment/pumps/', {'label':'New','product_type':'PMS','tank':self.tank.id}, format='json')
            self.assertEqual(created.status_code, 201, created.data)
            pump_id = created.data['id']
            original = self.client.get(f'/api/station/equipment/pumps/{pump_id}/mappings/').data[0]['id']
            corrected = self.client.patch(f'/api/station/equipment/pumps/{pump_id}/', {'tank':second.id,'mapping_reason':'Corrected mapping','mapping_expected_revision':original}, format='json')
            stale = self.client.patch(f'/api/station/equipment/pumps/{pump_id}/', {'tank':third.id,'mapping_reason':'Competing correction','mapping_expected_revision':original}, format='json')
        self.assertEqual(corrected.status_code, 200, corrected.data)
        self.assertEqual(stale.status_code, 400)
        self.assertEqual(Pump.objects.get(pk=pump_id).tank_id, second.id)
        history = self.client.get(f'/api/station/equipment/pumps/{pump_id}/mappings/').data
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]['supersedes'], history[1]['id'])
        self.assertEqual(history[0]['reason'], 'Corrected mapping')
        self.assertFalse(history[1]['is_current'])
        self.client.force_authenticate(self.manager)
        self.assertEqual(len(self.client.get(f'/api/station/equipment/pumps/{pump_id}/mappings/').data), 2)
        self.client.force_authenticate(self.foreign_owner)
        self.assertEqual(self.client.get(f'/api/station/equipment/pumps/{pump_id}/mappings/').status_code, 404)

    def test_competing_price_corrections_reject_stale_revision(self):
        self.client.force_authenticate(self.owner)
        payload = {'product_type':'PMS', 'kind':'selling', 'amount':'15', 'effective_from':'2026-02-01'}
        original = self.client.post('/api/station/prices/', payload, format='json')
        payload.update(amount='16', reason='first correction', expected_revision=original.data['id'])
        first = self.client.post('/api/station/prices/', payload, format='json')
        self.assertEqual(first.status_code, 201, first.data)
        payload.update(amount='17', reason='stale correction')
        stale = self.client.post('/api/station/prices/', payload, format='json')
        self.assertEqual(stale.status_code, 400)
        self.assertEqual(ProductPrice.objects.get(is_current=True).amount, Decimal('16'))
        self.assertEqual(ProductPrice.objects.count(), 2)

    def test_operational_admin_is_read_only_and_station_scoped(self):
        own = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-01-01')
        foreign_manager = User.objects.create_user(username='fm', station=self.other, role='manager')
        foreign = DailyEntry.objects.create(station=self.other, manager=foreign_manager, entry_date='2026-01-01')
        request = RequestFactory().get('/admin/')
        request.user = self.owner
        view = admin.site._registry[DailyEntry]
        self.assertFalse(view.has_add_permission(request))
        self.assertFalse(view.has_change_permission(request, own))
        self.assertFalse(view.has_delete_permission(request, own))
        self.assertIn(own, view.get_queryset(request))
        self.assertNotIn(foreign, view.get_queryset(request))

    def test_idempotency_replay_rejects_changed_payload_and_other_manager(self):
        key = str(uuid4())
        payload = {'entry_date':'2026-02-01', 'pump_readings':[{'pump':self.pump.id, 'closing_reading':'100'}], 'tank_readings':[{'tank':self.tank.id, 'closing_reading':'1000'}], 'financial_transactions':[]}
        first = self.client.post('/api/daily-entries/', payload, format='json', HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(first.status_code, 201, first.data)
        replay = self.client.post('/api/daily-entries/', payload, format='json', HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.data['id'], first.data['id'])
        payload['pump_readings'][0]['closing_reading'] = '200'
        self.assertEqual(self.client.post('/api/daily-entries/', payload, format='json', HTTP_IDEMPOTENCY_KEY=key).status_code, 400)
        another = User.objects.create_user(username='another', station=self.station, role='manager')
        self.client.force_authenticate(another)
        payload['pump_readings'][0]['closing_reading'] = '100'
        self.assertEqual(self.client.post('/api/daily-entries/', payload, format='json', HTTP_IDEMPOTENCY_KEY=key).status_code, 400)
        self.assertEqual(DailyEntry.objects.count(), 1)
        self.assertEqual(DailyEntry.objects.get().pump_readings.get().closing_reading, Decimal('100'))


class DemoRegressionTests(TestCase):
    def test_seed_demo_first_day_and_next_day(self):
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            call_command('seed_demo', days=1, stdout=StringIO())
        baseline = DailyEntry.objects.filter(status='submitted').order_by('entry_date').first()
        self.assertEqual(baseline.calculation_status, 'unavailable')
        self.assertTrue(DailyResult.objects.filter(daily_entry__entry_date__gt=baseline.entry_date).exists())


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row-lock semantics')
class PostgreSQLCompetingPriceTests(TransactionTestCase):
    def test_concurrent_corrections_only_one_wins(self):
        station = Station.objects.create(name='Concurrent')
        owner = User.objects.create_user(username='concurrent_owner', station=station, role='owner')
        price = ProductPrice.objects.create(station=station, product_type='PMS', kind='selling', amount='10', effective_from='2026-02-01', created_by=owner)
        barrier = Barrier(2)

        def correct(amount):
            close_old_connections()
            client = APIClient()
            client.force_authenticate(User.objects.get(pk=owner.pk))
            barrier.wait(timeout=10)
            response = client.post('/api/station/prices/', {'product_type':'PMS', 'kind':'selling', 'amount':amount, 'effective_from':'2026-02-01', 'expected_revision':price.id, 'reason':'Competing correction'}, format='json')
            close_old_connections()
            return response.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted([pool.submit(correct, amount) for amount in ('11', '12')], key=id)
            statuses = sorted(future.result(timeout=20) for future in statuses)
        self.assertEqual(statuses, [201, 400])
        self.assertEqual(ProductPrice.objects.filter(is_current=True).count(), 1)
        self.assertEqual(ProductPrice.objects.count(), 2)
