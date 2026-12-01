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
        from daily_ops.models import PumpReading, TankReading, FinancialTransaction
        entry = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date=day, status='submitted', submitted_at=__import__('django.utils.timezone', fromlist=['now']).now())
        PumpReading.objects.create(daily_entry=entry, pump=self.pump, closing_reading=pump)
        TankReading.objects.create(daily_entry=entry, tank=self.tank, closing_reading=tank)
        FinancialTransaction.objects.create(daily_entry=entry, product_type='PMS', transaction_type='POS', amount='100')
        return {'id':entry.id}

    def test_first_day_submission_preserves_facts_evidence_and_next_day_progress(self):
        from daily_ops.api.views import calculate_submitted_entry
        first = self.draft('2026-02-01')
        first_entry = DailyEntry.objects.get(pk=first['id'])
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            calculate_submitted_entry(first_entry)
        self.assertEqual(first_entry.calculation_status, 'unavailable')
        self.assertEqual(first_entry.financial_transactions.get().amount, Decimal('100'))
        second = self.draft('2026-02-02', pump='110', tank='990')
        second_entry = DailyEntry.objects.get(pk=second['id'])
        calculate_submitted_entry(second_entry)
        self.assertEqual(second_entry.calculation_status, 'available')
        self.assertEqual(DailyResult.objects.get(daily_entry=second_entry).pump_volume, Decimal('10'))
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get(f'/api/daily-entries/{first_entry.id}/').status_code, 200)
        self.client.force_authenticate(self.foreign_owner)
        self.assertEqual(self.client.get(f'/api/daily-entries/{first_entry.id}/').status_code, 404)

    def test_calculation_write_failure_rolls_back_result_and_owner_can_retry(self):
        from daily_ops.api.views import calculate_submitted_entry
        previous = DailyEntry.objects.get(pk=self.draft('2026-02-01')['id'])
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            calculate_submitted_entry(previous)
        entry = DailyEntry.objects.get(pk=self.draft('2026-02-02', pump='110', tank='990')['id'])
        def fail_after_write(entry, simulation):
            DailyResult.objects.create(daily_entry=entry)
            raise IntegrityError('simulated failure after insert')
        with patch('daily_ops.api.views.save_daily_result', side_effect=fail_after_write), self.assertLogs('daily_ops.api.views', level='ERROR'):
            calculate_submitted_entry(entry)
        self.assertEqual(entry.calculation_status, 'unavailable')
        self.assertFalse(DailyResult.objects.filter(daily_entry=entry).exists())
        self.assertEqual(entry.financial_transactions.count(), 1)
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.post(f'/api/daily-entries/{entry.id}/retry-calculation/', {}, format='json').status_code, 410)

    def test_missing_price_preserves_submission_for_later_recovery(self):
        from daily_ops.api.views import calculate_submitted_entry
        previous = DailyEntry.objects.get(pk=self.draft('2026-02-01')['id'])
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            calculate_submitted_entry(previous)
        ProductSettings.objects.all().delete()
        entry = DailyEntry.objects.get(pk=self.draft('2026-02-02', pump='110', tank='990')['id'])
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            calculate_submitted_entry(entry)
        self.assertEqual(entry.calculation_status, 'unavailable')
        self.assertIn('No product settings', entry.calculation_reason)
        self.assertTrue(DailyEntry.objects.filter(pk=entry.id, status='submitted').exists())
        self.assertEqual(entry.financial_transactions.count(), 1)

    def test_negative_movement_preserves_facts_without_reporting_profit(self):
        from daily_ops.api.views import calculate_submitted_entry
        previous = DailyEntry.objects.get(pk=self.draft('2026-02-01')['id'])
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            calculate_submitted_entry(previous)
        entry = DailyEntry.objects.get(pk=self.draft('2026-02-02', pump='90', tank='990')['id'])
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            calculate_submitted_entry(entry)
        self.assertEqual(entry.calculation_status, 'unavailable')
        self.assertIn('Negative pump movement', entry.calculation_reason)
        self.assertEqual(entry.pump_readings.get().closing_reading, Decimal('90'))
        self.assertFalse(DailyResult.objects.filter(daily_entry=entry).exists())

    def test_unavailable_latest_revision_does_not_show_older_result(self):
        from daily_ops.api.views import calculate_submitted_entry
        baseline = DailyEntry.objects.get(pk=self.draft('2026-02-01')['id'])
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            calculate_submitted_entry(baseline)
        original = DailyEntry.objects.get(pk=self.draft('2026-02-02', pump='110', tank='990')['id'])
        calculate_submitted_entry(original)
        newer = DailyEntry.objects.get(pk=self.draft('2026-02-02', pump='90', tank='990')['id'])
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            calculate_submitted_entry(newer)
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get('/api/reports/daily-results/').data['results'], [])
        self.assertTrue(DailyResult.objects.filter(daily_entry=original).exists())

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
        first = self.client.post('/api/trading-days/2026-02-01/financial/draft/', {}, format='json')
        self.assertEqual(first.status_code, 201)
        replay = self.client.post('/api/trading-days/2026-02-01/financial/draft/', {}, format='json')
        self.assertEqual(replay.data['id'], first.data['id'])
        changed = self.client.post('/api/trading-days/2026-02-01/financial/draft/', {'reason':'changed'}, format='json')
        self.assertEqual(changed.status_code, 400)
        another = User.objects.create_user(username='another', station=self.station, role='manager')
        self.client.force_authenticate(another)
        self.assertEqual(self.client.post('/api/trading-days/2026-02-01/financial/draft/', {}, format='json').status_code, 400)


class DemoRegressionTests(TestCase):
    def test_seed_demo_first_day_and_next_day(self):
        from daily_ops.models import StageRevision
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            call_command('seed_demo', days=1, stdout=StringIO())
            entries = StageRevision.objects.filter(stage='operational', status='submitted').order_by('day__trading_date')
            self.assertEqual(entries.count(), 2)
            self.assertEqual(entries.first().calculation_status, 'unavailable')
            self.assertTrue(all(reading.opening_source_id for reading in entries.last().readings.all()))
            self.assertTrue(all(reading.evidence.exists() for entry in entries for reading in entry.readings.all()))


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
