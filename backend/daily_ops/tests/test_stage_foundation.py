from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from daily_ops.models import Station, User, TradingDay, StageRevision, StageReading, Tank


class StageStorageFoundationTests(TestCase):
    def setUp(self):
        self.station = Station.objects.create(name='Station')
        self.user = User.objects.create_user(username='manager', station=self.station)
        self.day = TradingDay.objects.create(station=self.station, trading_date='2026-12-01')

    def test_one_day_per_station_and_date(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            TradingDay.objects.create(station=self.station, trading_date='2026-12-01')
        other = Station.objects.create(name='Other')
        TradingDay.objects.create(station=other, trading_date='2026-12-01')

    def test_independent_drafts_and_submission_fields(self):
        operational = StageRevision.objects.create(day=self.day, stage='operational', created_by=self.user)
        StageRevision.objects.create(day=self.day, stage='financial', created_by=self.user)
        with self.assertRaises(IntegrityError), transaction.atomic():
            StageRevision.objects.create(day=self.day, stage='operational', created_by=self.user)
        with self.assertRaises(IntegrityError), transaction.atomic():
            StageRevision.objects.filter(pk=operational.pk).update(status='submitted')
        StageRevision.objects.filter(pk=operational.pk).update(status='submitted', submitted_by=self.user, submitted_at=timezone.now())
        StageRevision.objects.create(day=self.day, stage='operational', created_by=self.user)

    def test_zero_and_missing_opening_are_distinct(self):
        rev = StageRevision.objects.create(day=self.day, stage='operational', created_by=self.user)
        tank = Tank.objects.create(station=self.station, label='A', product_type='PMS')
        reading = StageReading.objects.create(revision=rev, tank=tank, closing=0, opening=0)
        self.assertEqual(reading.opening, 0)
        reading.opening = None
        reading.save(update_fields=['opening'])
        self.assertIsNone(StageReading.objects.get(pk=reading.pk).opening)
        with self.assertRaises(IntegrityError), transaction.atomic():
            StageReading.objects.create(revision=rev, closing=0)


class StageDeadlineTests(TestCase):
    def test_noon_boundary_uses_lagos_time(self):
        from datetime import date, datetime, timezone
        from daily_ops.services.stage_deadlines import is_late, submission_deadline
        day = date(2026, 12, 1)
        self.assertEqual(submission_deadline(day).isoformat(), '2026-12-02T12:00:00+01:00')
        self.assertFalse(is_late(day, datetime(2026, 12, 2, 11, 0, tzinfo=timezone.utc)))
        self.assertTrue(is_late(day, datetime(2026, 12, 2, 11, 0, 1, tzinfo=timezone.utc)))
        with self.assertRaises(ValueError):
            is_late(day, datetime(2026, 12, 2, 12, 0))


from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class StageMigrationTests(TransactionTestCase):
    previous = [('daily_ops', '0022_invalidate_existing_stale_results')]
    target = [('daily_ops', '0029_stagerevision_needs_legacy_review')]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_additive_migration_preserves_legacy_submission_and_result(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.previous)
        apps = executor.loader.project_state(self.previous).apps
        station = apps.get_model('daily_ops', 'Station').objects.create(name='Legacy')
        user = apps.get_model('daily_ops', 'User').objects.create(username='legacy', station_id=station.id)
        entry = apps.get_model('daily_ops', 'DailyEntry').objects.create(
            station_id=station.id, manager_id=user.id, entry_date='2026-01-01',
            status='submitted', submitted_at=timezone.now(), calculation_status='available')
        result = apps.get_model('daily_ops', 'DailyResult').objects.create(daily_entry_id=entry.id, pump_volume=12)
        tank = apps.get_model('daily_ops', 'Tank').objects.create(station_id=station.id, label='Legacy tank', product_type='PMS')
        pump = apps.get_model('daily_ops', 'Pump').objects.create(station_id=station.id, label='Legacy pump', product_type='PMS')
        pump_reading = apps.get_model('daily_ops', 'PumpReading').objects.create(daily_entry_id=entry.id, pump_id=pump.id, closing_reading=50)
        tank_reading = apps.get_model('daily_ops', 'TankReading').objects.create(daily_entry_id=entry.id, tank_id=tank.id, closing_reading=500)
        evidence = apps.get_model('daily_ops', 'TankReadingEvidence').objects.create(tank_reading_id=tank_reading.id, image='legacy/photo.png', uploaded_by_id=user.id)
        financial = apps.get_model('daily_ops', 'FinancialTransaction').objects.create(daily_entry_id=entry.id, transaction_type='POS', amount=10)
        delivery = apps.get_model('daily_ops', 'FuelDelivery').objects.create(tank_id=tank.id, delivery_date='2026-01-01', quantity=100)
        executor = MigrationExecutor(connection)
        executor.migrate(self.target)
        apps = executor.loader.project_state(self.target).apps
        self.assertTrue(apps.get_model('daily_ops', 'DailyEntry').objects.filter(pk=entry.pk, status='submitted').exists())
        self.assertEqual(apps.get_model('daily_ops', 'DailyResult').objects.get(pk=result.pk).pump_volume, 12)
        self.assertEqual(apps.get_model('daily_ops', 'PumpReading').objects.get(pk=pump_reading.pk).closing_reading, 50)
        self.assertEqual(apps.get_model('daily_ops', 'TankReading').objects.get(pk=tank_reading.pk).closing_reading, 500)
        self.assertEqual(apps.get_model('daily_ops', 'TankReadingEvidence').objects.get(pk=evidence.pk).image.name, 'legacy/photo.png')
        self.assertEqual(apps.get_model('daily_ops', 'FinancialTransaction').objects.get(pk=financial.pk).amount, 10)
        self.assertEqual(apps.get_model('daily_ops', 'FuelDelivery').objects.get(pk=delivery.pk).quantity, 100)
        self.assertFalse(apps.get_model('daily_ops', 'TradingDay').objects.exists())


class ExistingUnverifiedStageMigrationTests(TransactionTestCase):
    old = [('daily_ops', '0027_stagerevision_draft_owner_stagerevision_legacy_entry_and_more')]
    new = [('daily_ops', '0028_stagerevision_needs_equipment_review')]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_existing_unverified_submission_is_flagged_without_changing_facts(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.old)
        apps = executor.loader.project_state(self.old).apps
        station = apps.get_model('daily_ops', 'Station').objects.create(name='legacy stages')
        user = apps.get_model('daily_ops', 'User').objects.create(username='stage-legacy', station_id=station.id)
        day = apps.get_model('daily_ops', 'TradingDay').objects.create(station_id=station.id, trading_date='2026-02-01')
        revision = apps.get_model('daily_ops', 'StageRevision').objects.create(day_id=day.id, stage='operational', status='submitted', created_by_id=user.id, submitted_by_id=user.id, submitted_at=timezone.now(), notes='preserve fact')
        tank = apps.get_model('daily_ops', 'Tank').objects.create(station_id=station.id, label='Historical tank', product_type='PMS')
        reading = apps.get_model('daily_ops', 'StageReading').objects.create(revision_id=revision.id, tank_id=tank.id, closing='42')
        from uuid import uuid4
        evidence = apps.get_model('daily_ops', 'StageEvidence').objects.create(revision_id=revision.id, reading_id=reading.id, file='historical/evidence.png', uploaded_by_id=user.id, request_key=uuid4(), sha256='a' * 64)
        executor = MigrationExecutor(connection)
        executor.migrate(self.new)
        apps = executor.loader.project_state(self.new).apps
        migrated = apps.get_model('daily_ops', 'StageRevision').objects.get(pk=revision.pk)
        self.assertTrue(migrated.needs_equipment_review)
        self.assertEqual(migrated.status, 'submitted')
        self.assertEqual(migrated.notes, 'preserve fact')
        self.assertEqual(apps.get_model('daily_ops', 'StageReading').objects.get(pk=reading.id).closing, 42)
        self.assertEqual(apps.get_model('daily_ops', 'StageEvidence').objects.get(pk=evidence.id).file.name, 'historical/evidence.png')


class ExistingLegacyLineageMigrationTests(TransactionTestCase):
    old = [('daily_ops', '0028_stagerevision_needs_equipment_review')]
    new = [('daily_ops', '0029_stagerevision_needs_legacy_review')]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_unlinked_legacy_stage_is_flagged_without_modifying_either_record(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.old)
        apps = executor.loader.project_state(self.old).apps
        station = apps.get_model('daily_ops', 'Station').objects.create(name='legacy lineage')
        user = apps.get_model('daily_ops', 'User').objects.create(username='lineage', station_id=station.id)
        legacy = apps.get_model('daily_ops', 'DailyEntry').objects.create(station_id=station.id, manager_id=user.id, entry_date='2026-02-01', status='submitted', submitted_at=timezone.now(), notes='legacy fact')
        day = apps.get_model('daily_ops', 'TradingDay').objects.create(station_id=station.id, trading_date='2026-02-01')
        stage = apps.get_model('daily_ops', 'StageRevision').objects.create(day_id=day.id, stage='financial', status='submitted', created_by_id=user.id, submitted_by_id=user.id, submitted_at=timezone.now(), notes='new fact')
        executor = MigrationExecutor(connection)
        executor.migrate(self.new)
        apps = executor.loader.project_state(self.new).apps
        migrated = apps.get_model('daily_ops', 'StageRevision').objects.get(pk=stage.pk)
        self.assertTrue(migrated.needs_legacy_review)
        self.assertIsNone(migrated.legacy_entry_id)
        self.assertEqual(migrated.notes, 'new fact')
        self.assertEqual(apps.get_model('daily_ops', 'DailyEntry').objects.get(pk=legacy.pk).notes, 'legacy fact')
