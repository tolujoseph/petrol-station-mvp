from decimal import Decimal
from unittest.mock import patch
from django.contrib.auth.models import Permission, Group
from django.core.exceptions import ValidationError
from django.db import connection, transaction, IntegrityError
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient
from daily_ops.models import Station, User, Tank, TankCapacityAttestation, PhysicalCalculation
from daily_ops.services.physical import calculate
from daily_ops.tests import test_physical


class CumulativePhysicalTests(TestCase):
    setUp = test_physical.PhysicalTests.setUp
    run_calc = test_physical.PhysicalTests.run_calc

    def test_zero_capacity_rejected_in_equipment_attestation_and_snapshot(self):
        response = self.client.post('/api/station/equipment/tanks/', {'label':'zero', 'product_type':'PMS', 'capacity':'0'}, format='json')
        self.assertEqual(response.status_code, 400)
        url = f'/api/station/equipment/tanks/{self.tank.id}/capacity-attestations/'
        response = self.client.post(url, {'trading_date':'2026-01-01', 'capacity':'0', 'reason':'investigate'}, format='json')
        self.assertEqual(response.status_code, 400)
        with self.assertRaises(ValidationError):
            TankCapacityAttestation.objects.create(tank=self.tank, trading_date=self.day.trading_date, capacity=0, reason='x', recorded_by=self.user)
        self.tank.capacity = 0
        with self.assertRaises(ValidationError): self.tank.save()
        # A historical invalid value is retained but never accepted as capacity.
        with self.assertRaises(IntegrityError), transaction.atomic():
            Tank.objects.filter(pk=self.tank.id).update(capacity=0, low_stock_threshold=0)
        Tank.objects.filter(pk=self.tank.id).update(capacity=0, low_stock_threshold=0, legacy_invalid_capacity=True)
        snapshot = self.rev.equipment_snapshot; snapshot.tank_capacities = {str(self.tank.id): '0'}; snapshot.save()
        result = self.run_calc().payload
        self.assertEqual(result['status'], 'incomplete')
        self.assertFalse(result['tank_groups'][0]['capacity_known'])
        self.assertIsNone(result['tank_groups'][0]['sales_related_tank_volume'])
        self.assertEqual(Tank.objects.get(pk=self.tank.id).capacity, 0)
        inventory = self.client.get('/api/station/inventory/').data
        self.assertIsNone(inventory['tanks'][0]['capacity'])
        self.assertTrue(inventory['tanks'][0]['current_capacity_invalid'])
        repaired = Tank.objects.get(pk=self.tank.id); repaired.capacity = 2000; repaired.save()
        self.assertFalse(Tank.objects.get(pk=self.tank.id).legacy_invalid_capacity)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Tank.objects.filter(pk=self.tank.id).update(capacity=0)

    def test_legacy_zero_attestation_is_visible_invalid_and_can_be_superseded(self):
        TankCapacityAttestation.objects.bulk_create([TankCapacityAttestation(tank=self.tank, trading_date=self.day.trading_date, capacity=0, legacy_invalid_capacity=True, reason='Legacy record', recorded_by=self.user)])
        endpoint = f'/api/station/equipment/tanks/{self.tank.id}/capacity-attestations/'
        history = self.client.get(endpoint).data
        self.assertTrue(history[0]['legacy_invalid_capacity'])
        previous = self.run_calc()
        self.assertEqual(previous.status, 'incomplete')
        self.assertFalse(previous.payload['tank_groups'][0]['capacity_known'])
        response = self.client.post(endpoint, {'trading_date':'2026-01-01', 'capacity':'2000', 'reason':'Verified tank records', 'expected_revision':history[0]['id']}, format='json')
        self.assertEqual(response.status_code, 201)
        previous.refresh_from_db(); self.assertFalse(previous.current)
        self.assertEqual(self.run_calc().status, 'available')
        self.assertEqual(self.tank.capacity_attestations.count(), 2)

    def test_historical_threshold_survives_current_change_and_zero_stock(self):
        self.tank.low_stock_threshold = 300; self.tank.save()
        group = self.run_calc().payload['tank_groups'][0]
        self.assertEqual(Decimal(group['low_stock_threshold']), 900)
        self.assertTrue(group['low_stock']); self.assertEqual(group['threshold_snapshot'], self.rev.equipment_snapshot_id)
        inventory = self.client.get('/api/station/inventory/').data['tanks'][0]
        self.assertTrue(inventory['low_stock']); self.assertEqual(Decimal(inventory['low_stock_threshold']), 900)
        self.assertEqual(Decimal(inventory['current_low_stock_threshold']), 300)
        from datetime import date
        from daily_ops.models import TradingDay, StageRevision, StageReading
        from daily_ops.services.stages import capture_equipment_snapshot
        next_snapshot = capture_equipment_snapshot(self.station, self.user, date(2026, 1, 2))
        later_day = TradingDay.objects.create(station=self.station, trading_date=date(2026, 1, 2))
        later = StageRevision.objects.create(day=later_day, stage='operational', status='submitted', created_by=self.user, submitted_by=self.user, submitted_at=timezone.now(), equipment_snapshot=next_snapshot)
        StageReading.objects.create(revision=later, tank=self.tank, opening=900, closing=890)
        StageReading.objects.create(revision=later, nozzle=self.nozzle, opening='104.25', closing='114.25', mapping=self.mapping)
        next_group = calculate(later)['tank_groups'][0]
        self.assertEqual(Decimal(next_group['low_stock_threshold']), 300)
        self.assertFalse(next_group['low_stock'])
        self.assertEqual(Decimal(calculate(self.rev)['tank_groups'][0]['low_stock_threshold']), 900)
        self.tr.closing = 0; self.tr.save()
        group = calculate(self.rev)['tank_groups'][0]
        self.assertTrue(group['low_stock'])

    def test_missing_threshold_has_no_alert_but_valid_physical_totals(self):
        snapshot = self.rev.equipment_snapshot; snapshot.tank_thresholds = None; snapshot.save()
        result = self.run_calc()
        self.assertEqual(result.status, 'available')
        group = result.payload['tank_groups'][0]
        self.assertIsNone(group['low_stock']); self.assertIsNone(group['low_stock_threshold'])
        self.assertTrue(group['low_stock_assessment_reason'])
        self.assertEqual(Decimal(group['sales_related_tank_volume']), 100)
        self.assertIsNone(self.client.get('/api/station/inventory/').data['tanks'][0]['low_stock'])

    def test_invalid_historical_threshold_is_not_fabricated(self):
        snapshot = self.rev.equipment_snapshot
        for value in [None, '-1', 'NaN', 'Infinity', 'invalid', True]:
            with self.subTest(threshold=value):
                snapshot.tank_thresholds = {str(self.tank.id): value}; snapshot.save()
                payload = calculate(self.rev); group = payload['tank_groups'][0]
                self.assertEqual(payload['status'], 'available')
                self.assertIsNone(group['low_stock']); self.assertIsNone(group['low_stock_threshold'])
                self.assertTrue(group['low_stock_assessment_reason'])
                self.assertEqual(Decimal(group['sales_related_tank_volume']), 100)

    def test_threshold_attestations_are_audited_scoped_and_keep_every_result(self):
        snapshot = self.rev.equipment_snapshot; snapshot.tank_thresholds = None; snapshot.save()
        prior = self.run_calc()
        endpoint = f'/api/station/equipment/tanks/{self.tank.id}/threshold-attestations/'
        data = {'trading_date':'2026-01-01', 'threshold':'950', 'reason':'Verified station records'}
        manager = User.objects.create_user(username='threshold-manager', station=self.station, role='manager')
        self.client.force_authenticate(manager); self.assertEqual(self.client.post(endpoint, data, format='json').status_code, 404)
        foreign_station = Station.objects.create(name='Other'); foreign = User.objects.create_user(username='threshold-other', station=foreign_station, role='owner')
        self.client.force_authenticate(foreign); self.assertEqual(self.client.post(endpoint, data, format='json').status_code, 404)
        self.client.force_authenticate(self.user); response = self.client.post(endpoint, data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        # The limit drives a warning only: no figure depends on it, so the result stands.
        prior.refresh_from_db(); self.assertTrue(prior.current)
        url = '/api/trading-days/2026-01-01/physical/'
        shown = self.client.get(url).data; group = shown['tank_groups'][0]
        self.assertEqual(shown['id'], prior.id); self.assertTrue(group['low_stock']); self.assertEqual(group['threshold_attestation'], response.data['id'])
        self.assertEqual(self.client.post(endpoint, data, format='json').status_code, 400)
        with patch('daily_ops.services.alerts.schedule_refresh', side_effect=RuntimeError('failure')):
            with self.assertRaises(RuntimeError):
                self.client.post(endpoint, {**data,'expected_revision':response.data['id'], 'threshold':'500'}, format='json')
        self.assertEqual(self.tank.threshold_attestations.count(), 1)
        corrected = self.client.post(endpoint, {**data, 'expected_revision':response.data['id'], 'threshold':'500', 'reason':'Corrected original records'}, format='json')
        self.assertEqual(corrected.status_code, 201)
        self.assertEqual(corrected.data['supersedes'], response.data['id'])
        prior.refresh_from_db(); self.assertTrue(prior.current); self.assertIsNone(prior.payload['tank_groups'][0]['low_stock'])
        self.assertFalse(self.client.get(url).data['tank_groups'][0]['low_stock'])
        self.assertFalse(PhysicalCalculation.objects.exclude(pk=prior.pk).exists())
        self.assertEqual(len(self.client.get(endpoint).data), 2)

    def test_combined_invalid_capacity_and_unknown_threshold_remain_separate(self):
        snap = self.rev.equipment_snapshot; snap.tank_capacities[str(self.tank.id)] = '0'; snap.tank_thresholds = None; snap.save()
        result = self.run_calc().payload
        self.assertEqual(result['status'], 'incomplete')
        self.assertFalse(result['tank_groups'][0]['capacity_known'])
        self.assertIsNone(result['tank_groups'][0]['low_stock'])
        self.assertIsNone(result['station_totals']['sales_related_tank_volume'])
        self.assertEqual(Decimal(result['nozzles'][0]['movement']), Decimal('104.25'))


class AdminStationIsolationTests(TestCase):
    def setUp(self):
        self.station = Station.objects.create(name='Station Alpha')
        self.other = Station.objects.create(name='Station Beta Secret')
        self.staff = User.objects.create_user(username='adminstaff', password='test-password', is_staff=True, station=self.station)
        self.foreign = User.objects.create_user(username='foreign-secret', station=self.other, role='owner')
        self.staff.user_permissions.set(Permission.objects.filter(content_type__app_label__in=['daily_ops','auth']))
        self.tank = Tank.objects.create(station=self.station, label='Tank Alpha', product_type='PMS')
        self.foreign_tank = Tank.objects.create(station=self.other, label='Tank Beta Secret', product_type='PMS')
        self.group = Group.objects.create(name='privileged-group')
        self.staff.groups.add(self.group)
        self.client.force_login(self.staff)

    def test_lists_objects_and_filters_are_station_scoped(self):
        for path, own, secret in [('/admin/daily_ops/station/', 'Station Alpha', 'Station Beta Secret'),
                                  ('/admin/daily_ops/user/', 'adminstaff', 'foreign-secret'),
                                  ('/admin/daily_ops/tank/', 'Tank Alpha', 'Tank Beta Secret')]:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, own); self.assertNotContains(response, secret)
        self.assertIn(self.client.get(f'/admin/daily_ops/tank/{self.foreign_tank.pk}/change/').status_code, (302, 403, 404))
        self.assertIn(self.client.get(f'/admin/daily_ops/user/{self.foreign.pk}/change/').status_code, (302, 403, 404))
        self.assertIn(self.client.get(f'/admin/daily_ops/station/{self.other.pk}/change/').status_code, (302, 403, 404))
        self.assertEqual(self.client.get('/admin/auth/group/').status_code, 403)

    def test_staff_cannot_edit_users_stations_groups_or_run_bulk_actions(self):
        response = self.client.post(f'/admin/daily_ops/user/{self.staff.id}/change/', {'is_superuser':'on', 'station':self.other.id, 'role':'owner'})
        self.assertIn(response.status_code, (403, 405))
        response = self.client.post('/admin/daily_ops/user/', {'action':'delete_selected', '_selected_action':self.foreign.id})
        self.assertNotContains(response, 'value="delete_selected"')
        self.assertEqual(self.client.post(f'/admin/auth/group/{self.group.id}/change/', {'name':'escalated'}).status_code, 403)
        self.assertEqual(self.client.get('/admin/auth/group/add/').status_code, 403)
        self.assertEqual(self.client.post(f'/admin/daily_ops/user/{self.staff.id}/password/', {'password1':'x','password2':'x'}).status_code, 403)
        self.staff.refresh_from_db(); self.assertFalse(self.staff.is_superuser); self.assertEqual(self.staff.station, self.station)
        self.assertTrue(User.objects.filter(pk=self.foreign.id).exists())

    def test_superuser_platform_administration_is_preserved(self):
        superuser = User.objects.create_superuser(username='platform-admin', password='test-password')
        self.client.force_login(superuser)
        self.assertContains(self.client.get('/admin/daily_ops/station/'), 'Station Beta Secret')
        self.assertContains(self.client.get('/admin/daily_ops/user/'), 'foreign-secret')
        self.assertEqual(self.client.get('/admin/auth/group/').status_code, 200)


class CumulativeMigrationTests(TransactionTestCase):
    def tearDown(self):
        executor = MigrationExecutor(connection); executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_legacy_zero_and_results_are_preserved_without_fabricated_threshold(self):
        old = [('daily_ops', '0032_invalidate_unverified_capacity_results')]
        new = [('daily_ops', '0034_tank_legacy_invalid_capacity_and_more')]
        ex = MigrationExecutor(connection); ex.migrate(old); apps = ex.loader.project_state(old).apps
        station = apps.get_model('daily_ops','Station').objects.create(name='Legacy')
        user = apps.get_model('daily_ops','User').objects.create(username='legacy-zero', station_id=station.id)
        tank = apps.get_model('daily_ops','Tank').objects.create(station_id=station.id, label='Legacy tank', product_type='PMS', capacity=0, low_stock_threshold=0)
        snap = apps.get_model('daily_ops','EquipmentSnapshot').objects.create(station_id=station.id, recorded_by_id=user.id, effective_from='2025-01-01', tank_ids=[tank.id], nozzle_ids=[], tank_capacities={str(tank.id):'0'})
        old_attestation = apps.get_model('daily_ops','TankCapacityAttestation').objects.create(tank_id=tank.id, trading_date='2026-01-01', capacity=0, reason='preserved', recorded_by_id=user.id)
        day = apps.get_model('daily_ops','TradingDay').objects.create(station_id=station.id, trading_date='2026-01-01')
        rev = apps.get_model('daily_ops','StageRevision').objects.create(day_id=day.id, stage='operational', status='submitted', created_by_id=user.id, submitted_by_id=user.id, submitted_at=timezone.now(), equipment_snapshot_id=snap.id)
        reading = apps.get_model('daily_ops','StageReading').objects.create(revision_id=rev.id, tank_id=tank.id, opening=0, closing=0)
        import uuid
        delivery = apps.get_model('daily_ops','StageDelivery').objects.create(revision_id=rev.id, tank_id=tank.id, delivery_date='2026-01-01', purchased=2, received=1)
        evidence = apps.get_model('daily_ops','StageEvidence').objects.create(revision_id=rev.id, delivery_id=delivery.id, file='legacy/document.pdf', uploaded_by_id=user.id, request_key=uuid.uuid4(), sha256='a'*64)
        result = apps.get_model('daily_ops','PhysicalCalculation').objects.create(station_id=station.id, revision_id=rev.id, trading_date='2026-01-01', calculated_by_id=user.id, status='available', payload={'preserve':True})
        ex = MigrationExecutor(connection); ex.migrate(new); apps = ex.loader.project_state(new).apps
        old_tank = apps.get_model('daily_ops','Tank').objects.get(pk=tank.id)
        self.assertEqual(old_tank.capacity, 0); self.assertTrue(old_tank.legacy_invalid_capacity)
        self.assertTrue(apps.get_model('daily_ops','TankCapacityAttestation').objects.get(pk=old_attestation.id).legacy_invalid_capacity)
        migrated = apps.get_model('daily_ops','EquipmentSnapshot').objects.get(pk=snap.id)
        self.assertIsNone(migrated.tank_thresholds); self.assertEqual(migrated.tank_capacities[str(tank.id)], '0')
        self.assertEqual(apps.get_model('daily_ops','StageReading').objects.get(pk=reading.id).opening, 0)
        self.assertEqual(apps.get_model('daily_ops','StageDelivery').objects.get(pk=delivery.id).received, 1)
        self.assertEqual(apps.get_model('daily_ops','StageEvidence').objects.get(pk=evidence.id).file.name, 'legacy/document.pdf')
        calculated = apps.get_model('daily_ops','PhysicalCalculation').objects.get(pk=result.id)
        self.assertFalse(calculated.current); self.assertEqual(calculated.payload, {'preserve':True})
