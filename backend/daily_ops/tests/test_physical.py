from datetime import date
from decimal import Decimal
from unittest.mock import patch
from django.db import transaction
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from daily_ops.models import (Station, User, Tank, Pump, Nozzle, PumpTankMapping, EquipmentSnapshot,
    TradingDay, StageRevision, StageReading, StageDelivery, StageMovement, ProductReconciliationSettings, PhysicalCalculation, DailyEntry, TankReading)
from daily_ops.services.physical import calculate_day
from daily_ops.services.stages import invalidate_after_revision


class PhysicalTests(TestCase):
    def setUp(self):
        self.station = Station.objects.create(name='A')
        self.user = User.objects.create_user(username='owner3', role='owner', station=self.station)
        self.day = TradingDay.objects.create(station=self.station, trading_date=date(2026, 1, 1))
        self.tank = Tank.objects.create(station=self.station, label='T', product_type='PMS', capacity=2000, low_stock_threshold=900)
        self.pump = Pump.objects.create(station=self.station, label='P', product_type='PMS')
        self.nozzle = Nozzle.objects.create(pump=self.pump, label='N')
        self.mapping = PumpTankMapping.objects.create(pump=self.pump, tank=self.tank, effective_from='2025-01-01', recorded_by=self.user)
        snapshot = EquipmentSnapshot.objects.create(station=self.station, effective_from='2025-01-01', recorded_by=self.user, nozzle_ids=[self.nozzle.id], tank_ids=[self.tank.id], tank_capacities={str(self.tank.id): '2000.00'}, tank_thresholds={str(self.tank.id): '900.00'})
        self.rev = StageRevision.objects.create(day=self.day, stage='operational', status='submitted', created_by=self.user, submitted_by=self.user, submitted_at=timezone.now(), equipment_snapshot=snapshot)
        self.nr = StageReading.objects.create(revision=self.rev, nozzle=self.nozzle, opening=0, closing=Decimal('104.25'), mapping=self.mapping)
        self.tr = StageReading.objects.create(revision=self.rev, tank=self.tank, opening=1000, closing=900)
        self.settings = ProductReconciliationSettings.objects.create(station=self.station, product_type='PMS', effective_from='2025-01-01', created_by=self.user)
        self.client = APIClient(); self.client.force_authenticate(self.user)

    def run_calc(self):
        return calculate_day(self.station, self.day.trading_date, self.user)[0]

    def test_raw_and_adjusted_are_independent_and_retry_is_idempotent(self):
        row = self.run_calc(); group = row.payload['tank_groups'][0]
        self.assertEqual(Decimal(group['raw_difference']), Decimal('4.25'))
        self.assertFalse(group['raw_within_tolerance'])
        self.assertEqual(Decimal(group['adjusted_shortage']), 0)
        self.assertTrue(group['adjusted_within_tolerance'])
        self.assertTrue(group['low_stock'])
        self.assertEqual(self.run_calc().id, row.id)
        self.assertEqual(PhysicalCalculation.objects.count(), 1)

    def test_multiple_deliveries_and_non_sales(self):
        StageDelivery.objects.create(revision=self.rev, tank=self.tank, delivery_date=self.day.trading_date, purchased=20, received=18)
        StageDelivery.objects.create(revision=self.rev, tank=self.tank, delivery_date=self.day.trading_date, purchased=20, received=22)
        StageMovement.objects.create(revision=self.rev, tank=self.tank, kind='return', quantity=4, through_nozzle=True)
        StageMovement.objects.create(revision=self.rev, tank=self.tank, kind='vehicle', quantity=5, through_nozzle=True)
        StageMovement.objects.create(revision=self.rev, tank=self.tank, kind='generator', quantity=3, through_nozzle=False)
        group = self.run_calc().payload
        self.assertEqual([Decimal(d['shortage']) for d in group['deliveries']], [2, -2])
        t = group['tank_groups'][0]
        self.assertEqual(Decimal(t['tank_movement']), 140)
        self.assertEqual(Decimal(t['sales_related_tank_volume']), 132)
        self.assertEqual(Decimal(t['chargeable_pump_volume']), Decimal('95.25'))

    def test_missing_gap_negative_and_zero_are_distinct(self):
        self.nr.opening = None; self.nr.save()
        p = self.run_calc().payload
        self.assertEqual(p['status'], 'incomplete'); self.assertIsNone(p['products'][0]['raw_shortages'])
        PhysicalCalculation.objects.all().delete()
        self.nr.opening = 0; self.nr.closing = 0; self.nr.save()
        self.tr.opening = 900; self.tr.save()
        p = self.run_calc().payload
        self.assertEqual(p['status'], 'available'); self.assertIsNone(p['tank_groups'][0]['observed_calibration_rate'])
        PhysicalCalculation.objects.all().delete()
        self.nr.opening = 1; self.nr.save()
        self.assertEqual(self.run_calc().payload['nozzles'][0]['status'], 'unavailable')

    def test_invalidation_rollback_and_station_isolation(self):
        row = self.run_calc()
        try:
            with transaction.atomic():
                invalidate_after_revision(self.rev)
                raise RuntimeError('roll back')
        except RuntimeError:
            pass
        row.refresh_from_db(); self.assertTrue(row.current)
        invalidate_after_revision(self.rev)
        row.refresh_from_db(); self.assertFalse(row.current)
        self.assertEqual(PhysicalCalculation.objects.count(), 1)
        other = Station.objects.create(name='B'); user = User.objects.create_user(username='other3', station=other)
        self.client.force_authenticate(user)
        result = self.client.get('/api/trading-days/2026-01-01/physical/')
        self.assertEqual(result.data['status'], 'unavailable')
        self.assertEqual(self.client.get('/api/station/inventory/').data['tanks'], [])

    def test_failure_does_not_create_partial_result_or_erase_facts(self):
        with patch('daily_ops.services.physical.calculate', side_effect=RuntimeError('failure')):
            with self.assertRaises(RuntimeError): self.run_calc()
        self.assertFalse(PhysicalCalculation.objects.exists())
        self.assertEqual(StageReading.objects.filter(revision=self.rev).count(), 2)

    def test_api_results_and_history(self):
        url = '/api/trading-days/2026-01-01/physical/'
        self.assertEqual(self.client.get(url).data['status'], 'unavailable')
        self.assertEqual(self.client.post(url).status_code, 201)
        self.assertEqual(self.client.post(url).status_code, 200)
        self.assertEqual(len(self.client.get(url, {'history': 'true'}).data), 1)
        inventory = self.client.get('/api/station/inventory/').data
        self.assertEqual(inventory['tanks'][0]['closing_stock'], '900.00')

    def test_multiple_nozzles_pumps_and_products_do_not_net(self):
        n2 = Nozzle.objects.create(pump=self.pump, label='N2')
        p2 = Pump.objects.create(station=self.station, label='P2', product_type='PMS')
        n3 = Nozzle.objects.create(pump=p2, label='N3')
        m2 = PumpTankMapping.objects.create(pump=p2, tank=self.tank, effective_from='2025-01-01', recorded_by=self.user)
        t2 = Tank.objects.create(station=self.station, label='AGO', product_type='AGO')
        p3 = Pump.objects.create(station=self.station, label='P3', product_type='AGO')
        n4 = Nozzle.objects.create(pump=p3, label='N4')
        m3 = PumpTankMapping.objects.create(pump=p3, tank=t2, effective_from='2025-01-01', recorded_by=self.user)
        ProductReconciliationSettings.objects.create(station=self.station, product_type='AGO', effective_from='2025-01-01', created_by=self.user)
        snap = self.rev.equipment_snapshot; snap.nozzle_ids += [n2.id, n3.id, n4.id]; snap.tank_ids += [t2.id]; snap.tank_capacities[str(t2.id)] = '2000.00'; snap.save()
        StageReading.objects.create(revision=self.rev, nozzle=n2, opening=0, closing=10, mapping=self.mapping)
        StageReading.objects.create(revision=self.rev, nozzle=n3, opening=0, closing=20, mapping=m2)
        StageReading.objects.create(revision=self.rev, nozzle=n4, opening=0, closing=80, mapping=m3)
        StageReading.objects.create(revision=self.rev, tank=t2, opening=1000, closing=900)
        result = self.run_calc().payload
        self.assertEqual(len(result['pumps']), 3)
        self.assertEqual(Decimal(next(x for x in result['tank_groups'] if x['tank'] == self.tank.id)['pump_movement']), Decimal('134.25'))
        ago = next(x for x in result['products'] if x['product'] == 'AGO')
        pms = next(x for x in result['products'] if x['product'] == 'PMS')
        self.assertEqual(Decimal(ago['raw_shortages']), 20)
        self.assertEqual(Decimal(pms['raw_excesses']), Decimal('34.25'))

    def test_exact_tolerance_boundaries(self):
        self.nr.closing = Decimal('104.20'); self.nr.save()
        self.settings.physical_tolerance = Decimal('4.2'); self.settings.save()
        t = self.run_calc().payload['tank_groups'][0]
        self.assertTrue(t['raw_within_tolerance'])
        self.assertTrue(t['adjusted_within_tolerance'])
        PhysicalCalculation.objects.all().delete()
        self.nr.closing = Decimal('104.19'); self.nr.save()
        t = self.run_calc().payload['tank_groups'][0]
        self.assertFalse(t['adjusted_within_tolerance'])

    def test_missing_mapping_gap_invalid_consumption_and_unknown_tank(self):
        self.nr.mapping = None; self.nr.opening_gap = True; self.nr.save()
        StageMovement.objects.create(revision=self.rev, tank=self.tank, kind='generator', quantity=200, through_nozzle=False)
        extra = Tank.objects.create(station=self.station, label='inactive', product_type='PMS')
        StageDelivery.objects.create(revision=self.rev, tank=extra, delivery_date=self.day.trading_date, purchased=1, received=1)
        result = self.run_calc().payload
        self.assertEqual(result['status'], 'incomplete')
        self.assertTrue(any('without an applicable reading' in r for r in result['reasons']))
        self.assertIsNone(result['tank_groups'][0]['chargeable_pump_volume'])
        self.assertTrue(any('Intervening' in r for r in result['nozzles'][0]['reasons']))


    def test_settings_effective_date_and_mapping_reference(self):
        ProductReconciliationSettings.objects.create(station=self.station, product_type='PMS', effective_from='2026-02-01', calibration_rate=Decimal('0.10'), created_by=self.user)
        t = self.run_calc().payload['tank_groups'][0]
        self.assertEqual(t['settings'], self.settings.id)
        self.assertEqual(Decimal(t['calibration_rate']), Decimal('0.0425'))
        self.assertEqual(self.run_calc().payload['nozzles'][0]['mapping'], self.mapping.id)

    def test_negative_tank_and_excess_return_are_unavailable(self):
        self.tr.closing = 1100; self.tr.save()
        StageMovement.objects.create(revision=self.rev, tank=self.tank, kind='return', quantity=200, through_nozzle=True)
        group = self.run_calc().payload['tank_groups'][0]
        self.assertIsNone(group['sales_related_tank_volume'])
        self.assertTrue(any('Negative tank' in reason for reason in group['reasons']))
        self.assertTrue(any('exceeds pump' in reason for reason in group['reasons']))

    def test_invalidation_preserves_later_runs_and_other_station(self):
        first = self.run_calc()
        later_day = TradingDay.objects.create(station=self.station, trading_date=date(2026, 1, 2))
        later = StageRevision.objects.create(day=later_day, stage='operational', status='submitted', created_by=self.user, submitted_by=self.user, submitted_at=timezone.now(), equipment_snapshot=self.rev.equipment_snapshot)
        saved = PhysicalCalculation.objects.create(station=self.station, revision=later, trading_date=later_day.trading_date, calculated_by=self.user, status='available', payload={'original': 'preserved'})
        other = Station.objects.create(name='other')
        other_user = User.objects.create_user(username='independent', station=other)
        other_day = TradingDay.objects.create(station=other, trading_date=self.day.trading_date)
        other_rev = StageRevision.objects.create(day=other_day, stage='operational', status='submitted', created_by=other_user, submitted_by=other_user, submitted_at=timezone.now())
        other_result = PhysicalCalculation.objects.create(station=other, revision=other_rev, trading_date=other_day.trading_date, calculated_by=other_user, status='available', payload={})
        invalidate_after_revision(self.rev)
        first.refresh_from_db(); saved.refresh_from_db(); other_result.refresh_from_db()
        self.assertFalse(first.current); self.assertFalse(saved.current); self.assertTrue(other_result.current)
        self.assertEqual(saved.payload, {'original': 'preserved'})
        later.refresh_from_db(); self.assertTrue(later.calculation_reason.startswith('Invalidated by'))

    def test_missing_settings_preserves_raw_result_and_incomplete_totals(self):
        self.settings.delete()
        result = self.run_calc().payload
        self.assertEqual(result['status'], 'incomplete')
        self.assertEqual(Decimal(result['tank_groups'][0]['raw_difference']), Decimal('4.25'))
        self.assertIsNone(result['tank_groups'][0]['raw_within_tolerance'])
        self.assertIsNone(result['station_totals']['raw_excesses'])

    def test_inventory_capacity_and_missing_station_totals(self):
        result = self.client.get('/api/station/inventory/').data
        self.assertTrue(result['tanks'][0]['low_stock'])
        self.assertEqual(Decimal(result['tanks'][0]['capacity_utilisation']), Decimal('0.45'))
        Tank.objects.create(station=self.station, label='missing', product_type='PMS')
        result = self.client.get('/api/station/inventory/').data
        self.assertFalse(result['totals_complete']); self.assertIsNone(result['closing_stock'])
        self.assertIsNone(result['products'][0]['closing_stock'])



    def test_missing_settings_can_be_added_then_recalculated(self):
        self.settings.delete()
        before = self.run_calc(); self.assertEqual(before.status, 'incomplete')
        response = self.client.post('/api/station/product-reconciliation/', {'product_type': 'PMS', 'effective_from': '2025-01-01'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        before.refresh_from_db(); self.assertFalse(before.current)
        self.assertEqual(self.run_calc().status, 'available')

    def test_failed_replacement_rolls_back_invalidation(self):
        previous = self.run_calc()
        newer = StageRevision.objects.create(day=self.day, stage='operational', status='submitted', created_by=self.user, submitted_by=self.user, submitted_at=timezone.now(), equipment_snapshot=self.rev.equipment_snapshot)
        StageReading.objects.create(revision=newer, nozzle=self.nozzle, opening=0, closing=10, mapping=self.mapping)
        StageReading.objects.create(revision=newer, tank=self.tank, opening=1000, closing=990)
        with patch('daily_ops.services.physical.PhysicalCalculation.objects.create', side_effect=RuntimeError('database failure')):
            with self.assertRaises(RuntimeError): self.run_calc()
        previous.refresh_from_db(); self.assertTrue(previous.current)
        self.assertEqual(StageReading.objects.filter(revision=newer).count(), 2)



    def test_inventory_uses_latest_unsuperseded_legacy_closing(self):
        legacy = DailyEntry.objects.create(station=self.station, manager=self.user, entry_date='2026-01-02', status='submitted', submitted_at=timezone.now())
        source = TankReading.objects.create(daily_entry=legacy, tank=self.tank, closing_reading=850)
        item = self.client.get('/api/station/inventory/').data['tanks'][0]
        self.assertEqual(item['source_legacy_reading'], source.id)
        self.assertEqual(Decimal(item['closing_stock']), 850)
        self.assertIsNone(item['source_stage_reading'])

    def test_physical_calculation_does_not_claim_financial_report_complete(self):
        self.run_calc()
        result = self.client.get('/api/reports/daily-results/', {'date': '2026-01-01'}).data
        self.assertFalse(result['completeness']['totals_complete'])
        self.assertEqual(result['completeness']['unavailable_calculation_days'], 1)

    def test_future_or_other_product_mapping_does_not_make_group_available(self):
        self.mapping.effective_from = date(2026, 2, 1); self.mapping.save()
        result = self.run_calc().payload
        self.assertEqual(result['status'], 'incomplete')
        self.assertEqual(result['products'][0]['status'], 'unavailable')
        self.assertIsNone(result['tank_groups'][0]['pump_movement'])



    def test_opposite_discrepancies_in_same_product_remain_separate(self):
        second = Tank.objects.create(station=self.station, label='T2', product_type='PMS')
        pump = Pump.objects.create(station=self.station, label='other pump', product_type='PMS')
        nozzle = Nozzle.objects.create(pump=pump, label='other nozzle')
        mapping = PumpTankMapping.objects.create(pump=pump, tank=second, effective_from='2025-01-01', recorded_by=self.user)
        snapshot = self.rev.equipment_snapshot; snapshot.tank_ids += [second.id]; snapshot.nozzle_ids += [nozzle.id]; snapshot.tank_capacities[str(second.id)] = '2000.00'; snapshot.save()
        StageReading.objects.create(revision=self.rev, tank=second, opening=1000, closing=900)
        StageReading.objects.create(revision=self.rev, nozzle=nozzle, opening=0, closing=Decimal('95.75'), mapping=mapping)
        product = self.run_calc().payload['products'][0]
        self.assertEqual(Decimal(product['raw_excesses']), Decimal('4.25'))
        self.assertEqual(Decimal(product['raw_shortages']), Decimal('4.25'))



    def test_physical_results_do_not_block_independent_price_changes(self):
        self.run_calc()
        response = self.client.post('/api/station/prices/', {'product_type': 'PMS', 'kind': 'selling', 'amount': '800', 'effective_from': '2026-01-01'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(PhysicalCalculation.objects.get().current)


from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class PhysicalMigrationTests(TransactionTestCase):
    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_migration_preserves_legacy_and_stage_facts(self):
        old = [('daily_ops', '0029_stagerevision_needs_legacy_review')]
        new = [('daily_ops', '0030_physicalcalculation')]
        executor = MigrationExecutor(connection); executor.migrate(old)
        apps = executor.loader.project_state(old).apps
        station = apps.get_model('daily_ops', 'Station').objects.create(name='old')
        user = apps.get_model('daily_ops', 'User').objects.create(username='oldphysical', station_id=station.id)
        entry = apps.get_model('daily_ops', 'DailyEntry').objects.create(station_id=station.id, manager_id=user.id, entry_date='2026-01-01', status='submitted', submitted_at=timezone.now(), notes='legacy')
        day = apps.get_model('daily_ops', 'TradingDay').objects.create(station_id=station.id, trading_date='2026-01-02')
        stage = apps.get_model('daily_ops', 'StageRevision').objects.create(day_id=day.id, stage='operational', status='submitted', created_by_id=user.id, submitted_by_id=user.id, submitted_at=timezone.now(), notes='stage')
        executor = MigrationExecutor(connection); executor.migrate(new)
        apps = executor.loader.project_state(new).apps
        self.assertEqual(apps.get_model('daily_ops', 'DailyEntry').objects.get(pk=entry.id).notes, 'legacy')
        self.assertEqual(apps.get_model('daily_ops', 'StageRevision').objects.get(pk=stage.id).notes, 'stage')
        self.assertFalse(apps.get_model('daily_ops', 'PhysicalCalculation').objects.exists())


class OptionalCapacityTests(TestCase):
    setUp = PhysicalTests.setUp
    def test_unconfigured_capacity_does_not_block_reconciliation(self):
        from daily_ops.services.physical import calculate
        snapshot = self.rev.equipment_snapshot
        for capacities in (None, {}, {str(self.tank.pk): None}):
            with self.subTest(capacities=capacities):
                snapshot.tank_capacities = capacities
                snapshot.save(update_fields=['tank_capacities'])
                self.rev.equipment_snapshot = snapshot
                result = calculate(self.rev)
                self.assertEqual(result['status'], 'available')
                tank = result['tank_groups'][0]
                self.assertFalse(tank['capacity_known'])
                self.assertIsNone(tank['capacity_utilisation'])
                self.assertEqual(Decimal(tank['sales_related_tank_volume']), Decimal('100'))
                self.assertEqual(Decimal(tank['raw_difference']), Decimal('4.25'))
