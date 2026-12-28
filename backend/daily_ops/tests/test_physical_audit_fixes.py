from datetime import date
from decimal import Decimal
from unittest.mock import patch
from django.db import transaction, connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from daily_ops.tests import test_physical, test_stages_api
from daily_ops.models import (Tank, Pump, Nozzle, PumpTankMapping, StageReading, StageDelivery,
    StageMovement, PhysicalCalculation, Station, User, ProductReconciliationSettings, VerifiedOpening, StageEvidence)
from daily_ops.services.physical import calculate


class PhysicalAuditFixTests(TestCase):
    setUp = test_physical.PhysicalTests.setUp
    run_calc = test_physical.PhysicalTests.run_calc

    def test_unread_tank_delivery_invalidates_inventory_without_erasing_known_tank(self):
        extra = Tank.objects.create(station=self.station, label='inactive', product_type='PMS', active=False)
        StageDelivery.objects.create(revision=self.rev, tank=extra, delivery_date=self.day.trading_date, purchased=100, received=100)
        result = self.run_calc().payload
        self.assertEqual(result['status'], 'incomplete')
        self.assertEqual(Decimal(result['tank_groups'][0]['known_delivered_subtotal']), 0)
        inventory = self.client.get('/api/station/inventory/').data
        self.assertFalse(inventory['movement_totals_complete'])
        self.assertIsNone(inventory['delivered'])
        self.assertFalse(inventory['products'][0]['movement_totals_complete'])
        self.assertFalse(inventory['tanks'][0]['movement_totals_complete'])
        self.assertTrue(inventory['tanks'][0]['movement_incomplete_reasons'])
        self.assertEqual(Decimal(inventory['tanks'][0]['closing_stock']), 900)

    def test_mixed_dates_preserve_facts_and_known_subtotal(self):
        for when, amount in [('2025-12-31', 10), ('2026-01-01', 20), ('2026-01-02', 30)]:
            StageDelivery.objects.create(revision=self.rev, tank=self.tank, delivery_date=when, purchased=amount, received=amount)
        result = self.run_calc().payload
        self.assertEqual([d['attribution_valid'] for d in result['deliveries']], [False, True, False])
        group = result['tank_groups'][0]
        self.assertEqual(Decimal(group['known_delivered_subtotal']), 20)
        self.assertIsNone(group['delivered']); self.assertIsNone(group['tank_movement'])
        self.assertIsNone(group['sales_related_tank_volume'])
        self.assertEqual(self.rev.deliveries.count(), 3)
        self.assertFalse(result['totals_complete'])

    def test_capacity_boundaries_opening_and_closing(self):
        self.tr.opening = 2000; self.tr.closing = 2000; self.tr.save()
        group = calculate(self.rev)['tank_groups'][0]
        self.assertFalse(group['opening_capacity_exceeded']); self.assertFalse(group['closing_capacity_exceeded'])
        self.tr.opening = 2100; self.tr.closing = 900; self.tr.save()
        group = calculate(self.rev)['tank_groups'][0]
        self.assertTrue(group['opening_capacity_exceeded']); self.assertIsNone(group['sales_related_tank_volume'])
        self.tr.opening = 1900; self.tr.closing = 2001; self.tr.save()
        group = calculate(self.rev)['tank_groups'][0]
        self.assertTrue(group['closing_capacity_exceeded']); self.assertIsNone(group['sales_related_tank_volume'])

    def test_historical_snapshot_survives_later_capacity_change_and_inherited_opening(self):
        self.tank.capacity = 3000; self.tank.save()
        from daily_ops.models import TradingDay, StageRevision
        previous_day = TradingDay.objects.create(station=self.station, trading_date='2025-12-31')
        previous = StageRevision.objects.create(day=previous_day, stage='operational', status='submitted', created_by=self.user, submitted_by=self.user, submitted_at=timezone.now(), equipment_snapshot=self.rev.equipment_snapshot)
        previous_reading = StageReading.objects.create(revision=previous, tank=self.tank, closing=2100)
        self.tr.opening = 2100; self.tr.opening_source = previous_reading; self.tr.save()
        group = calculate(self.rev)['tank_groups'][0]
        self.assertEqual(Decimal(group['capacity']), 2000)
        self.assertTrue(group['opening_capacity_exceeded'])
        self.assertEqual(group['capacity_snapshot'], self.rev.equipment_snapshot_id)
        self.assertIsNone(group['sales_related_tank_volume'])

    def test_optional_capacity_attestation_preserves_history(self):
        snap = self.rev.equipment_snapshot; snap.tank_capacities = None; snap.save()
        before = self.run_calc()
        self.assertEqual(before.status, 'available')
        url = f'/api/station/equipment/tanks/{self.tank.pk}/capacity-attestations/'
        manager = User.objects.create_user(username='capacitymanager', station=self.station, role='manager')
        self.client.force_authenticate(manager)
        data = {'trading_date': '2026-01-01', 'capacity': '2000', 'reason': 'Owner inspected original tank records'}
        self.assertEqual(self.client.post(url, data, format='json').status_code, 404)
        other = Station.objects.create(name='Other'); foreign = User.objects.create_user(username='capacityforeign', station=other, role='owner')
        self.client.force_authenticate(foreign)
        self.assertEqual(self.client.post(url, data, format='json').status_code, 404)
        self.client.force_authenticate(self.user)
        response = self.client.post(url, data, format='json'); self.assertEqual(response.status_code, 201, response.data)
        before.refresh_from_db(); self.assertFalse(before.current)
        after = self.run_calc(); self.assertEqual(after.status, 'available')
        self.assertEqual(after.payload['tank_groups'][0]['capacity_attestation'], response.data['id'])
        self.assertEqual(self.client.post(url, data, format='json').status_code, 400)
        data.update(expected_revision=response.data['id'], capacity='800', reason='Corrected original records')
        corrected = self.client.post(url, data, format='json'); self.assertEqual(corrected.status_code, 201)
        after.refresh_from_db(); self.assertFalse(after.current)
        latest = self.run_calc(); self.assertEqual(latest.status, 'incomplete')
        self.assertTrue(latest.payload['tank_groups'][0]['opening_capacity_exceeded'])
        self.assertEqual(PhysicalCalculation.objects.count(), 3)

    def test_attestation_failure_rolls_back_new_record_and_invalidation(self):
        before = self.run_calc()
        url = f'/api/station/equipment/tanks/{self.tank.pk}/capacity-attestations/'
        with patch('daily_ops.services.physical.invalidate', side_effect=RuntimeError('failure')):
            with self.assertRaises(RuntimeError):
                self.client.post(url, {'trading_date': '2026-01-01', 'capacity': '2500', 'reason': 'verified'}, format='json')
        before.refresh_from_db(); self.assertTrue(before.current)
        self.assertFalse(self.tank.capacity_attestations.exists())

    def test_combined_multiple_products_never_publish_partial_inventory_totals(self):
        other = Tank.objects.create(station=self.station, label='AGO', product_type='AGO', capacity=1000)
        pump = Pump.objects.create(station=self.station, label='AGO pump', product_type='AGO')
        nozzle = Nozzle.objects.create(pump=pump, label='AGO nozzle')
        mapping = PumpTankMapping.objects.create(pump=pump, tank=other, effective_from='2025-01-01', recorded_by=self.user)
        snap = self.rev.equipment_snapshot; snap.tank_ids.append(other.id); snap.nozzle_ids.append(nozzle.id); snap.tank_capacities[str(other.id)] = '1000'; snap.save()
        ProductReconciliationSettings.objects.create(station=self.station, product_type='AGO', effective_from='2025-01-01', created_by=self.user)
        StageReading.objects.create(revision=self.rev, tank=other, opening=1100, closing=900)
        StageReading.objects.create(revision=self.rev, nozzle=nozzle, opening=0, closing=100, mapping=mapping)
        StageDelivery.objects.create(revision=self.rev, tank=self.tank, delivery_date='2026-01-02', purchased=10, received=10)
        result = self.run_calc().payload
        self.assertEqual(result['status'], 'incomplete')
        self.assertTrue(next(t for t in result['tank_groups'] if t['tank'] == other.id)['opening_capacity_exceeded'])
        inventory = self.client.get('/api/station/inventory/').data
        self.assertFalse(inventory['movement_totals_complete']); self.assertIsNone(inventory['stock_depletion'])
        self.assertTrue(all(not p['movement_totals_complete'] for p in inventory['products']))


    def test_absent_null_and_invalid_capacities_are_unknown(self):
        snapshot = self.rev.equipment_snapshot
        cases = [{str(self.tank.pk): ''},
                 {str(self.tank.pk): 'not-a-number'}, {str(self.tank.pk): '-1'},
                 {str(self.tank.pk): 'NaN'}, {str(self.tank.pk): 'Infinity'},
                 {str(self.tank.pk): True}, {str(self.tank.pk): []},
                 {str(self.tank.pk): '1.234'}, {str(self.tank.pk): '1000000000000.00'}]
        for capacities in cases:
            with self.subTest(capacities=capacities):
                snapshot.tank_capacities = capacities; snapshot.save(update_fields=['tank_capacities'])
                self.rev.equipment_snapshot = snapshot
                payload = calculate(self.rev); group = payload['tank_groups'][0]
                self.assertFalse(group['capacity_known'])
                self.assertIsNone(group['capacity'])
                self.assertIsNone(group['sales_related_tank_volume'])
                self.assertEqual(payload['status'], 'incomplete')
                self.assertFalse(payload['totals_complete'])
                self.assertIsNone(payload['products'][0]['sales_related_tank_volume'])
                self.assertIsNone(payload['station_totals']['sales_related_tank_volume'])
                self.assertEqual(Decimal(payload['nozzles'][0]['movement']), Decimal('104.25'))

    def test_null_capacity_preserves_facts_then_owner_attests(self):
        import uuid
        snapshot = self.rev.equipment_snapshot
        snapshot.tank_capacities = {str(self.tank.id): None}; snapshot.save()
        delivery = StageDelivery.objects.create(revision=self.rev, tank=self.tank, delivery_date=self.day.trading_date, purchased=20, received=19)
        evidence = StageEvidence.objects.create(revision=self.rev, delivery=delivery, file='evidence/invoice.pdf', uploaded_by=self.user, request_key=uuid.uuid4(), sha256='a'*64)
        before = self.run_calc(); group = before.payload['tank_groups'][0]
        self.assertFalse(group['capacity_known']); self.assertEqual(Decimal(group['sales_related_tank_volume']), 119)
        self.assertEqual(Decimal(group['known_delivered_subtotal']), 19)
        inventory = self.client.get('/api/station/inventory/').data
        self.assertTrue(inventory['movement_totals_complete']); self.assertEqual(Decimal(inventory['stock_depletion']), 119)
        self.tank.capacity = 5000; self.tank.save()
        self.assertFalse(calculate(self.rev)['tank_groups'][0]['capacity_known'])
        url = f'/api/station/equipment/tanks/{self.tank.pk}/capacity-attestations/'
        response = self.client.post(url, {'trading_date': '2026-01-01', 'capacity': '2000', 'reason': 'Verified original records'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        before.refresh_from_db(); self.assertFalse(before.current)
        after = self.run_calc(); group = after.payload['tank_groups'][0]
        self.assertEqual(after.status, 'available'); self.assertEqual(Decimal(group['capacity']), 2000)
        self.assertEqual(group['capacity_attestation'], response.data['id'])
        self.assertEqual(Decimal(group['tank_movement']), 119)
        self.assertEqual(StageReading.objects.get(pk=self.tr.pk).opening, 1000)
        self.assertEqual(StageDelivery.objects.get(pk=delivery.pk).received, 19)
        self.assertEqual(StageEvidence.objects.get(pk=evidence.pk).file.name, 'evidence/invoice.pdf')

    def test_null_capacity_and_unattributed_delivery_combined_failure(self):
        snapshot = self.rev.equipment_snapshot
        snapshot.tank_capacities = {str(self.tank.id): None}; snapshot.save()
        delivery = StageDelivery.objects.create(revision=self.rev, tank=self.tank, delivery_date='2026-01-02', purchased=25, received=25)
        result = self.run_calc().payload; group = result['tank_groups'][0]
        self.assertFalse(group['capacity_known'])
        self.assertFalse(result['deliveries'][0]['attribution_valid'])
        self.assertIsNone(group['delivered']); self.assertIsNone(group['tank_movement'])
        self.assertIsNone(group['sales_related_tank_volume'])
        self.assertEqual(len(group['reasons']), 1)
        # The nozzle readings are valid, so the pump litres do not depend on the delivery.
        self.assertEqual(Decimal(result['products'][0]['chargeable_pump_volume']), Decimal('104.25'))
        self.assertFalse(self.client.get('/api/station/inventory/').data['movement_totals_complete'])
        self.assertTrue(StageDelivery.objects.filter(pk=delivery.pk).exists())



class DeliveryCorrectionAuditTests(TestCase):
    setUp = test_stages_api.StageAPITests.setUp
    create = test_stages_api.StageAPITests.create
    patch = test_stages_api.StageAPITests.patch
    upload = test_stages_api.StageAPITests.upload
    submit = test_stages_api.StageAPITests.submit

    def test_late_submission_and_audited_delivery_correction_preserve_facts_evidence(self):
        snapshot = self.station.equipment_snapshots.first(); snapshot.tank_capacities = {str(self.tank.id): '2000.00'}; snapshot.save()
        ProductReconciliationSettings.objects.create(station=self.station, product_type='PMS', effective_from='2026-01-01', created_by=self.owner)
        VerifiedOpening.objects.create(tank=self.tank, trading_date='2026-02-01', reading=1000, verified_by=self.owner)
        VerifiedOpening.objects.create(nozzle=self.nozzle, trading_date='2026-02-01', reading=0, verified_by=self.owner)
        rev = self.create('2026-02-01')
        rev = self.patch(rev, readings=[{'nozzle':self.nozzle.id, 'closing':'104.25'}, {'tank':self.tank.id, 'closing':'900'}], deliveries=[{'tank':self.tank.id, 'delivery_date':'2026-02-02', 'purchased':'100', 'received':'100'}])
        for reading in rev['readings']: self.upload(rev, reading['id'])
        import uuid
        from django.core.files.uploadedfile import SimpleUploadedFile
        evidence = self.api.post(f'/api/stage-revisions/{rev["id"]}/evidence/', {'delivery':str(rev['deliveries'][0]['id']), 'idempotency_key':str(uuid.uuid4()), 'image':SimpleUploadedFile('invoice.pdf', b'%PDF-1.4 invoice', content_type='application/pdf')}, format='multipart')
        self.assertEqual(evidence.status_code, 201)
        # A record accepted before misdated deliveries were refused at submission.
        with patch('daily_ops.services.submission_answers.impossible_fuel', return_value=[]):
            original = self.submit(rev)
        url = '/api/trading-days/2026-02-01/physical/'
        first = self.api.post(url); self.assertEqual(first.data['status'], 'incomplete')
        from daily_ops.models import TradingDay, StageRevision
        from daily_ops.services.physical import calculate_day
        later_day = TradingDay.objects.create(station=self.station, trading_date=date(2026, 2, 2))
        later = StageRevision.objects.create(day=later_day, stage='operational', status='submitted', created_by=self.manager, submitted_by=self.manager, submitted_at=timezone.now(), equipment_snapshot=snapshot)
        original_tank = StageReading.objects.get(revision_id=original['id'], tank=self.tank)
        original_nozzle = StageReading.objects.get(revision_id=original['id'], nozzle=self.nozzle)
        StageReading.objects.create(revision=later, tank=self.tank, opening=900, closing=890, opening_source=original_tank)
        StageReading.objects.create(revision=later, nozzle=self.nozzle, opening='104.25', closing='114.25', opening_source=original_nozzle, mapping=self.mapping)
        later_result, _ = calculate_day(self.station, later_day.trading_date, self.manager)
        self.assertTrue(later_result.current)
        correction = self.create('2026-02-01', reason='Correct recorded delivery date', expected_official_revision=original['id'])
        correction = self.patch(correction, readings=[{'nozzle':self.nozzle.id, 'closing':'104.25'}, {'tank':self.tank.id, 'closing':'900'}], deliveries=[{'tank':self.tank.id, 'delivery_date':'2026-02-01', 'purchased':'100', 'received':'100'}])
        for reading in correction['readings']: self.upload(correction, reading['id'])
        submitted = self.submit(correction)
        self.assertEqual(submitted['previous_revision'], original['id'])
        self.assertEqual(submitted['correction_reason'], 'Correct recorded delivery date')
        self.assertEqual(submitted['processing']['physical']['status'], 'available')
        self.assertEqual(submitted['processing']['following']['calculated'], [date(2026, 2, 2)])
        later_result.refresh_from_db(); self.assertFalse(later_result.current)
        later.refresh_from_db(); self.assertTrue(later.calculation_reason.startswith('Invalidated by'))
        latest = self.api.post(url); self.assertEqual(latest.data['status'], 'available')
        history = self.api.get(url, {'history':'true'}).data
        self.assertEqual(len(history), 2); self.assertFalse(history[1]['current'])
        self.assertEqual(StageDelivery.objects.get(revision_id=original['id']).delivery_date, date(2026, 2, 2))
        self.assertEqual(StageEvidence.objects.filter(revision_id=original['id']).count(), 3)
        self.assertTrue(StageEvidence.objects.filter(revision_id=original['id'], delivery__isnull=False).exists())


    def test_null_capacity_submission_requires_owner_attestation(self):
        snapshot = self.station.equipment_snapshots.first()
        snapshot.tank_capacities = {str(self.tank.id): None}; snapshot.save()
        ProductReconciliationSettings.objects.create(station=self.station, product_type='PMS', effective_from='2026-01-01', created_by=self.owner)
        VerifiedOpening.objects.create(tank=self.tank, trading_date='2026-02-01', reading=2100, verified_by=self.owner)
        VerifiedOpening.objects.create(nozzle=self.nozzle, trading_date='2026-02-01', reading=0, verified_by=self.owner)
        revision = self.create('2026-02-01')
        revision = self.patch(revision, readings=[{'nozzle':self.nozzle.id, 'closing':'104.25'}, {'tank':self.tank.id, 'closing':'900'}])
        for reading in revision['readings']: self.upload(revision, reading['id'])
        revision = self.submit(revision)
        physical_url = '/api/trading-days/2026-02-01/physical/'
        initial = self.api.post(physical_url)
        self.assertEqual(initial.data['status'], 'available')
        self.assertFalse(initial.data['tank_groups'][0]['capacity_known'])
        self.assertEqual(Decimal(initial.data['tank_groups'][0]['sales_related_tank_volume']), 1200)
        attest_url = f'/api/station/equipment/tanks/{self.tank.id}/capacity-attestations/'
        data = {'trading_date':'2026-02-01', 'capacity':'2000', 'reason':'Original tank records'}
        self.assertEqual(self.api.post(attest_url, data, format='json').status_code, 404)
        self.api.force_authenticate(self.owner)
        attestation = self.api.post(attest_url, data, format='json')
        self.assertEqual(attestation.status_code, 201)
        result = self.api.post(physical_url)
        self.assertEqual(result.data['status'], 'incomplete')
        self.assertTrue(result.data['tank_groups'][0]['opening_capacity_exceeded'])
        self.assertIsNone(result.data['tank_groups'][0]['sales_related_tank_volume'])
        self.assertEqual(StageEvidence.objects.filter(revision_id=revision['id']).count(), 2)
        self.assertEqual(StageReading.objects.get(revision_id=revision['id'], tank=self.tank).opening, 2100)



class CapacityMigrationTests(TransactionTestCase):
    def tearDown(self):
        executor = MigrationExecutor(connection); executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_old_results_invalidated_without_fabricating_capacity_or_changing_facts(self):
        old = [('daily_ops', '0030_physicalcalculation')]
        new = [('daily_ops', '0031_equipmentsnapshot_tank_capacities_and_more')]
        ex = MigrationExecutor(connection); ex.migrate(old); apps = ex.loader.project_state(old).apps
        station = apps.get_model('daily_ops', 'Station').objects.create(name='old')
        user = apps.get_model('daily_ops', 'User').objects.create(username='old-cap', station_id=station.id)
        tank = apps.get_model('daily_ops', 'Tank').objects.create(station_id=station.id, label='t', product_type='PMS', capacity=2000)
        snap = apps.get_model('daily_ops', 'EquipmentSnapshot').objects.create(station_id=station.id, effective_from='2025-01-01', recorded_by_id=user.id, tank_ids=[tank.id], nozzle_ids=[])
        day = apps.get_model('daily_ops', 'TradingDay').objects.create(station_id=station.id, trading_date='2026-01-01')
        rev = apps.get_model('daily_ops', 'StageRevision').objects.create(day_id=day.id, stage='operational', status='submitted', created_by_id=user.id, submitted_by_id=user.id, submitted_at=timezone.now(), equipment_snapshot_id=snap.id)
        reading = apps.get_model('daily_ops', 'StageReading').objects.create(revision_id=rev.id, tank_id=tank.id, opening=2100, closing=900)
        delivery = apps.get_model('daily_ops', 'StageDelivery').objects.create(revision_id=rev.id, tank_id=tank.id, delivery_date='2026-01-02', purchased=50, received=49)
        import uuid
        evidence = apps.get_model('daily_ops', 'StageEvidence').objects.create(revision_id=rev.id, delivery_id=delivery.id, file='old/invoice.pdf', uploaded_by_id=user.id, request_key=uuid.uuid4(), sha256='a'*64)
        saved = apps.get_model('daily_ops', 'PhysicalCalculation').objects.create(station_id=station.id, revision_id=rev.id, trading_date='2026-01-01', calculated_by_id=user.id, status='available', payload={'old':'preserve'})
        ex = MigrationExecutor(connection); ex.migrate(new); apps = ex.loader.project_state(new).apps
        self.assertIsNone(apps.get_model('daily_ops', 'EquipmentSnapshot').objects.get(pk=snap.id).tank_capacities)
        self.assertEqual(apps.get_model('daily_ops', 'StageReading').objects.get(pk=reading.id).opening, 2100)
        self.assertEqual(apps.get_model('daily_ops', 'StageDelivery').objects.get(pk=delivery.id).received, 49)
        self.assertEqual(apps.get_model('daily_ops', 'StageEvidence').objects.get(pk=evidence.id).file.name, 'old/invoice.pdf')
        row = apps.get_model('daily_ops', 'PhysicalCalculation').objects.get(pk=saved.id)
        self.assertFalse(row.current); self.assertEqual(row.payload, {'old':'preserve'})


class StrictCapacityMigrationTests(TransactionTestCase):
    def tearDown(self):
        executor = MigrationExecutor(connection); executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_existing_current_result_invalidated_without_fact_loss(self):
        old = [('daily_ops', '0031_equipmentsnapshot_tank_capacities_and_more')]
        new = [('daily_ops', '0032_invalidate_unverified_capacity_results')]
        ex = MigrationExecutor(connection); ex.migrate(old); apps = ex.loader.project_state(old).apps
        station = apps.get_model('daily_ops', 'Station').objects.create(name='Old station')
        user = apps.get_model('daily_ops', 'User').objects.create(username='strict-cap-migration', station_id=station.id)
        tank = apps.get_model('daily_ops', 'Tank').objects.create(station_id=station.id, label='t', product_type='PMS')
        snap = apps.get_model('daily_ops', 'EquipmentSnapshot').objects.create(station_id=station.id, effective_from='2025-01-01', recorded_by_id=user.id, tank_ids=[tank.id], nozzle_ids=[], tank_capacities={str(tank.id): None})
        day = apps.get_model('daily_ops', 'TradingDay').objects.create(station_id=station.id, trading_date='2026-01-01')
        rev = apps.get_model('daily_ops', 'StageRevision').objects.create(day_id=day.id, stage='operational', status='submitted', created_by_id=user.id, submitted_by_id=user.id, submitted_at=timezone.now(), equipment_snapshot_id=snap.id)
        reading = apps.get_model('daily_ops', 'StageReading').objects.create(revision_id=rev.id, tank_id=tank.id, opening=2100, closing=900)
        saved = apps.get_model('daily_ops', 'PhysicalCalculation').objects.create(station_id=station.id, revision_id=rev.id, trading_date='2026-01-01', calculated_by_id=user.id, status='available', payload={'original':'retained'})
        ex = MigrationExecutor(connection); ex.migrate(new); apps = ex.loader.project_state(new).apps
        self.assertEqual(apps.get_model('daily_ops', 'EquipmentSnapshot').objects.get(pk=snap.id).tank_capacities, {str(tank.id): None})
        self.assertEqual(apps.get_model('daily_ops', 'StageReading').objects.get(pk=reading.id).opening, 2100)
        result = apps.get_model('daily_ops', 'PhysicalCalculation').objects.get(pk=saved.id)
        self.assertFalse(result.current); self.assertEqual(result.payload, {'original':'retained'})
        self.assertIn('strict historical capacity', result.invalidation_reason)
