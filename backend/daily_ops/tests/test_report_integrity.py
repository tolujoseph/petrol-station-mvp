from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from daily_ops.models import DailyEntry, DailyResult, ProductSettings, Pump, ReconciliationSettings, Station, Tank, User
from daily_ops.services.invalidation import invalidate_downstream_results
from daily_ops.tests.answers import answer


class ReportIntegrityTests(TestCase):
    def setUp(self):
        self.station = Station.objects.create(name='Station A')
        self.other = Station.objects.create(name='Station B')
        self.manager = User.objects.create_user(username='manager_a', station=self.station, role='manager')
        self.owner = User.objects.create_user(username='owner_a', station=self.station, role='owner')
        self.other_manager = User.objects.create_user(username='manager_b', station=self.other, role='manager')
        self.other_owner = User.objects.create_user(username='owner_b', station=self.other, role='owner')
        self.pump = Pump.objects.create(station=self.station, label='P', product_type='PMS')
        self.tank = Tank.objects.create(station=self.station, label='T', product_type='PMS')
        ReconciliationSettings.objects.create(station=self.station, effective_from='2026-01-01')
        ProductSettings.objects.create(station=self.station, product_type='PMS', effective_from='2026-01-01', selling_price='10', landing_cost='5')
        self.client = APIClient()
        self.client.force_authenticate(self.manager)

    def create_draft(self, day, pump, tank):
        from daily_ops.models import PumpReading, TankReading
        entry = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date=day, status='draft')
        PumpReading.objects.create(daily_entry=entry, pump=self.pump, closing_reading=pump)
        TankReading.objects.create(daily_entry=entry, tank=self.tank, closing_reading=tank)
        return entry.id

    def submit(self, day, pump, tank, unavailable=False):
        from daily_ops.api.views import calculate_submitted_entry
        entry_id = self.create_draft(day, pump, tank)
        entry = DailyEntry.objects.get(pk=entry_id)
        entry.status = 'submitted'
        entry.submitted_at = timezone.now()
        entry.save(update_fields=['status','submitted_at'])
        if unavailable:
            with self.assertLogs('daily_ops.api.views', level='ERROR'):
                calculate_submitted_entry(entry)
        else:
            calculate_submitted_entry(entry)
        invalidate_downstream_results(entry)
        return entry_id, {'status':entry.status, 'calculation_status':entry.calculation_status}

    def stage_correction(self, legacy):
        response = self.client.post('/api/trading-days/2026-02-01/financial/draft/', {'legacy_entry':legacy, 'reason':'Correct historical figures'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        draft = response.data
        response = self.client.patch(f'/api/stage-revisions/{draft["id"]}/', {'expected_version':draft['version'], 'financial_facts':[{'classification':'gross_cash_sales','amount':'100'}, {'classification':'actual_remaining_cash','amount':'90'}]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return answer(self.client, response.data)

    def baseline_and_two_results(self):
        first, _ = self.submit('2026-02-01', '100', '1000', unavailable=True)
        second, second_response = self.submit('2026-02-02', '110', '990')
        third, third_response = self.submit('2026-02-03', '120', '980')
        self.assertEqual(second_response['calculation_status'], 'available')
        self.assertEqual(third_response['calculation_status'], 'available')
        return first, second, third

    def test_report_marks_partial_and_missing_separately(self):
        first, second, _ = self.baseline_and_two_results()
        self.client.force_authenticate(self.owner)
        params = {'start_date':'2026-02-01', 'end_date':'2026-02-04', 'group_by':'month'}
        response = self.client.get('/api/reports/daily-results/', params)
        self.assertEqual(response.status_code, 200)
        completeness = response.data['completeness']
        self.assertEqual(completeness['submitted_trading_days'], 3)
        self.assertEqual(completeness['available_calculation_days'], 2)
        self.assertEqual(completeness['unavailable_calculation_days'], 1)
        self.assertEqual(completeness['unavailable_calculations'][0]['entry_id'], first)
        self.assertIn('No previous official', completeness['unavailable_calculations'][0]['reason'])
        self.assertEqual(completeness['calendar_dates_without_submissions'], ['2026-02-04'])
        self.assertFalse(completeness['totals_complete'])
        month = response.data['results'][0]
        self.assertEqual(month['pump_volume'], '20.00')
        self.assertFalse(month['completeness']['totals_complete'])
        self.assertEqual(month['completeness']['calendar_dates_without_submissions_count'], 1)
        discrepancies = self.client.get('/api/reports/discrepancies/', {'start_date':'2026-02-01','end_date':'2026-02-04'})
        self.assertEqual(discrepancies.data['completeness'], completeness)
        exact = self.client.get('/api/reports/daily-results/', {'date':'2026-02-02'})
        self.assertTrue(exact.data['completeness']['totals_complete'])
        self.assertEqual(exact.data['results'][0]['pump_volume'], '10.00')
        unbounded = self.client.get('/api/reports/daily-results/', {'start_date':'2026-02-02'})
        self.assertIsNone(unbounded.data['completeness']['calendar_dates_without_submissions'])
        self.assertIsNone(unbounded.data['completeness']['totals_complete'])
        absent = self.client.get('/api/reports/daily-results/', {'date':'2026-02-04'})
        self.assertEqual(absent.data['results'], [])
        self.assertEqual(absent.data['completeness']['calendar_dates_without_submissions'], ['2026-02-04'])
        self.assertEqual(absent.data['completeness']['unavailable_calculation_days'], 0)
        self.assertFalse(absent.data['completeness']['totals_complete'])

    def test_historical_correction_invalidates_later_results_preserving_history_and_station(self):
        first, second, third = self.baseline_and_two_results()
        other = DailyEntry.objects.create(station=self.other, manager=self.other_manager, entry_date='2026-02-02', status='submitted', submitted_at=timezone.now(), calculation_status='available')
        other_result = DailyResult.objects.create(daily_entry=other, pump_volume='55')
        old_results = list(DailyResult.objects.filter(daily_entry_id__in=[second,third]).values_list('id','pump_volume'))
        draft = self.stage_correction(first)
        data = self.client.post(f'/api/stage-revisions/{draft["id"]}/submit/', {'expected_version':draft['version']}, format='json').data
        correction = data['id']
        self.assertEqual(data['status'], 'submitted')
        self.assertTrue(DailyEntry.objects.filter(pk=first, status='submitted').exists())
        from daily_ops.models import StageRevision
        self.assertTrue(StageRevision.objects.filter(pk=correction, status='submitted').exists())
        for entry in DailyEntry.objects.filter(pk__in=[second, third]):
            self.assertEqual(entry.calculation_status, 'unavailable')
            self.assertIn(f'revision {correction}', entry.calculation_reason)
        self.assertEqual(list(DailyResult.objects.filter(daily_entry_id__in=[second,third]).values_list('id','pump_volume')), old_results)
        other.refresh_from_db()
        self.assertEqual(other.calculation_status, 'available')
        self.assertTrue(DailyResult.objects.filter(pk=other_result.id).exists())
        self.client.force_authenticate(self.owner)
        detail = self.client.get(f'/api/daily-entries/{second}/').data
        self.assertFalse(detail['calculation_record']['is_current'])
        self.assertEqual(detail['calculation_record']['values']['pump_volume'], '10.00')
        self.assertIn(f'revision {correction}', detail['calculation_record']['calculation_reason'])
        response = self.client.get('/api/reports/daily-results/', {'start_date':'2026-02-01','end_date':'2026-02-03','group_by':'day'})
        self.assertEqual(response.data['completeness']['unavailable_calculation_days'], 3)
        self.assertEqual(response.data['completeness']['available_calculation_days'], 0)
        self.assertTrue(all(item['pump_volume'] is None for item in response.data['results']))
        self.client.force_authenticate(self.other_owner)
        self.assertEqual(self.client.get('/api/reports/daily-results/').data['results'][0]['pump_volume'], '55.00')

    def test_invalidation_failure_rolls_back_submission_and_prior_result_changes(self):
        from daily_ops.models import StageRevision
        from daily_ops.services.stages import invalidate_after_revision
        first, second, third = self.baseline_and_two_results()
        draft = self.stage_correction(first)
        def fail_after_updates(revision):
            invalidate_after_revision(revision)
            raise RuntimeError('simulated failure after invalidation')
        with patch('daily_ops.api.stages.invalidate_after_revision', side_effect=fail_after_updates):
            with self.assertRaises(RuntimeError):
                self.client.post(f'/api/stage-revisions/{draft["id"]}/submit/', {'expected_version':draft['version']}, format='json')
        self.assertEqual(StageRevision.objects.get(pk=draft['id']).status, 'draft')
        self.assertEqual(set(DailyEntry.objects.filter(pk__in=[second,third]).values_list('calculation_status', flat=True)), {'available'})
        self.assertEqual(DailyResult.objects.filter(daily_entry_id__in=[second,third]).count(), 2)


class ExistingStaleMigrationTests(TransactionTestCase):
    previous = [('daily_ops','0021_dailyentry_request_fingerprint')]
    target = [('daily_ops','0022_invalidate_existing_stale_results')]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_preexisting_historical_correction_invalidates_saved_downstream_result(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.previous)
        apps = executor.loader.project_state(self.previous).apps
        StationModel = apps.get_model('daily_ops', 'Station')
        UserModel = apps.get_model('daily_ops', 'User')
        Entry = apps.get_model('daily_ops', 'DailyEntry')
        Result = apps.get_model('daily_ops', 'DailyResult')
        station = StationModel.objects.create(name='A')
        other = StationModel.objects.create(name='B')
        user = UserModel.objects.create(username='a', station_id=station.id)
        other_user = UserModel.objects.create(username='b', station_id=other.id)
        early = datetime(2026,2,1,tzinfo=dt_timezone.utc)
        later = datetime(2026,2,3,tzinfo=dt_timezone.utc)
        downstream = Entry.objects.create(station_id=station.id, manager_id=user.id, entry_date='2026-02-02', status='submitted', submitted_at=early, calculation_status='available')
        result = Result.objects.create(daily_entry_id=downstream.id, pump_volume='10')
        Result.objects.filter(pk=result.pk).update(calculated_at=early)
        source = Entry.objects.create(station_id=station.id, manager_id=user.id, entry_date='2026-02-01', status='submitted', submitted_at=later, calculation_status='unavailable')
        unaffected = Entry.objects.create(station_id=other.id, manager_id=other_user.id, entry_date='2026-02-02', status='submitted', submitted_at=early, calculation_status='available')
        other_result = Result.objects.create(daily_entry_id=unaffected.id, pump_volume='55')
        Result.objects.filter(pk=other_result.pk).update(calculated_at=early)
        executor = MigrationExecutor(connection)
        executor.migrate(self.target)
        apps = executor.loader.project_state(self.target).apps
        Entry = apps.get_model('daily_ops', 'DailyEntry')
        Result = apps.get_model('daily_ops', 'DailyResult')
        revised = Entry.objects.get(pk=downstream.id)
        self.assertEqual(revised.calculation_status, 'unavailable')
        self.assertIn(f'entry {source.id}', revised.calculation_reason)
        self.assertEqual(Result.objects.get(pk=result.id).pump_volume, Decimal('10'))
        self.assertEqual(Entry.objects.get(pk=unaffected.id).calculation_status, 'available')
