from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db import connection
from django.db.models.deletion import ProtectedError
from django.core.exceptions import ValidationError as DjangoValidationError
from django.contrib import admin
from django.test import RequestFactory
from django.core.management import call_command
from io import StringIO
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient

from daily_ops.models import (DailyEntry, DailyResult, Nozzle, ProductPrice, ProductReconciliationSettings,
                              Pump, PumpTankMapping, Station, Tank, TankReading, User, VerifiedOpening)
from daily_ops.services.calculations import get_product_settings, calculate_tank_movement, MissingOpeningError


class FoundationTests(TestCase):
    def setUp(self):
        self.station = Station.objects.create(name='One')
        self.other = Station.objects.create(name='Other')
        self.owner = User.objects.create_user(username='owner', station=self.station, role=User.Role.OWNER)
        self.manager = User.objects.create_user(username='manager', station=self.station, role=User.Role.MANAGER)
        self.api = APIClient()
        self.api.force_authenticate(self.owner)
        self.tank = Tank.objects.create(station=self.station, label='T1', product_type='PMS')

    def test_equipment_creation_relationships_and_deactivation(self):
        response = self.api.post('/api/station/equipment/pumps/', {'label': 'P1', 'product_type': 'PMS', 'tank': self.tank.id}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        pump = Pump.objects.get(pk=response.data['id'])
        self.assertEqual(pump.tank, self.tank)
        self.assertEqual(PumpTankMapping.objects.filter(pump=pump, tank=self.tank).count(), 1)
        for label in ['N1', 'N2']:
            response = self.api.post('/api/station/equipment/nozzles/', {'label': label, 'pump': pump.id}, format='json')
            self.assertEqual(response.status_code, 201, response.data)
        response = self.api.patch(f'/api/station/equipment/tanks/{self.tank.pk}/', {'active': False}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        pump.refresh_from_db()
        self.assertFalse(pump.active)
        self.assertFalse(Nozzle.objects.filter(pump=pump, active=True).exists())
        self.assertEqual(PumpTankMapping.objects.filter(pump=pump).count(), 1)

    def test_duplicate_invalid_parents_and_station_isolation(self):
        foreign = Tank.objects.create(station=self.other, label='foreign', product_type='AGO')
        response = self.api.post('/api/station/equipment/pumps/', {'label': 'Bad', 'product_type': 'PMS', 'tank': foreign.pk}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Pump.objects.filter(label='Bad').exists())
        self.assertEqual(self.api.post('/api/station/equipment/tanks/', {'label': 'T1', 'product_type': 'PMS'}, format='json').status_code, 400)
        self.api.force_authenticate(self.manager)
        self.assertEqual(self.api.patch(f'/api/station/equipment/tanks/{foreign.pk}/', {'active': False}, format='json').status_code, 404)
        self.assertEqual(self.api.post('/api/station/equipment/tanks/', {'label': 'T2', 'product_type': 'PMS'}, format='json').status_code, 404)

    def test_openings_zero_correction_and_permissions(self):
        payload = {'tank': self.tank.id, 'trading_date': '2026-01-01', 'reading': '0'}
        response = self.api.post('/api/station/openings/', payload, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(VerifiedOpening.objects.get().reading, Decimal('0'))
        payload.update(reading='10', reason='Corrected verification')
        self.assertEqual(self.api.post('/api/station/openings/', payload, format='json').status_code, 201)
        self.assertEqual(VerifiedOpening.objects.count(), 2)
        self.api.force_authenticate(self.manager)
        self.assertEqual(len(self.api.get('/api/station/openings/', {'tank': self.tank.pk}).data), 2)
        self.assertEqual(self.api.post('/api/station/openings/', payload, format='json').status_code, 404)
        self.assertEqual(self.api.get('/api/station/openings/', {'nozzle': 999}).data, [])

    def test_verified_zero_opening_is_distinct_from_missing(self):
        entry = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-01-01')
        reading = TankReading.objects.create(daily_entry=entry, tank=self.tank, closing_reading=Decimal('0'))
        with self.assertRaises(MissingOpeningError):
            calculate_tank_movement(reading)
        VerifiedOpening.objects.create(tank=self.tank, trading_date='2026-01-01', reading='0', verified_by=self.owner)
        self.assertEqual(calculate_tank_movement(reading), Decimal('0'))

    def test_price_permissions_and_independent_values(self):
        today = date(2026, 12, 1)
        with patch('daily_ops.api.foundation.timezone.localdate', return_value=today):
            self.assertEqual(self.api.post('/api/station/prices/', {'product_type':'PMS', 'kind':'landing', 'amount':'100', 'effective_from':'2026-01-01'}, format='json').status_code, 201)
            self.api.force_authenticate(self.manager)
            response = self.api.post('/api/station/prices/', {'product_type':'PMS', 'kind':'selling', 'amount':'200', 'effective_from':str(today)}, format='json')
            self.assertEqual(response.status_code, 201, response.data)
            replay = self.api.post('/api/station/prices/', {'product_type':'PMS', 'kind':'selling', 'amount':'200', 'effective_from':str(today)}, format='json')
            self.assertEqual(replay.status_code, 200)
            correction = self.api.post('/api/station/prices/', {'product_type':'PMS', 'kind':'selling', 'amount':'210', 'effective_from':str(today), 'reason':'Corrected entry', 'expected_revision':response.data['id']}, format='json')
            self.assertEqual(correction.status_code, 201, correction.data)
            self.assertEqual(correction.data['supersedes'], response.data['id'])
            self.assertEqual(self.api.post('/api/station/prices/', {'product_type':'PMS', 'kind':'selling', 'amount':'201', 'landing_cost':'1', 'effective_from':str(today)}, format='json').status_code, 400)
            self.assertEqual(self.api.post('/api/station/prices/', {'product_type':'PMS', 'kind':'landing', 'amount':'1', 'effective_from':str(today)}, format='json').status_code, 400)
            self.assertEqual(self.api.post('/api/station/prices/', {'product_type':'AGO', 'kind':'selling', 'amount':'1', 'effective_from':'2026-11-30'}, format='json').status_code, 400)
        self.assertEqual(ProductPrice.objects.get(kind='landing').amount, Decimal('100'))
        self.assertEqual(ProductPrice.objects.filter(kind='selling').count(), 2)
        self.assertEqual(ProductPrice.objects.get(kind='selling', is_current=True).amount, Decimal('210'))

    def test_lagos_date_boundary(self):
        with patch('django.utils.timezone.now', return_value=datetime(2026, 11, 30, 23, 30, tzinfo=dt_timezone.utc)):
            self.api.force_authenticate(self.manager)
            response = self.api.post('/api/station/prices/', {'product_type':'PMS', 'kind':'selling', 'amount':'200', 'effective_from':'2026-12-01'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)

    def test_product_settings_defaults_unique_and_invalid(self):
        for product in ('PMS', 'AGO'):
            response = self.api.post('/api/station/product-reconciliation/', {'product_type': product, 'effective_from':'2026-01-01'}, format='json')
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(response.data['calibration_rate'], '0.042500')
            self.assertEqual(response.data['calibration_tolerance'], '0.000500')
            self.assertEqual(response.data['physical_tolerance'], '1.0000')
            self.assertEqual(response.data['financial_tolerance'], '1000.00')
            self.assertEqual(response.data['delivery_tolerance'], '0')
        response = self.api.post('/api/station/product-reconciliation/', {'product_type':'PMS', 'effective_from':'2026-01-01'}, format='json')
        self.assertEqual(response.status_code, 400)
        response = self.api.post('/api/station/product-reconciliation/', {'product_type':'PMS', 'effective_from':'2026-01-02', 'physical_tolerance':'-1'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.api.force_authenticate(self.manager)
        self.assertEqual(self.api.post('/api/station/product-reconciliation/', {'product_type':'PMS', 'effective_from':'2026-01-03'}, format='json').status_code, 404)
        self.assertEqual(ProductReconciliationSettings.objects.count(), 2)

    def test_existing_result_blocks_historical_changes_atomically(self):
        entry = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-02-01', status='submitted')
        DailyResult.objects.create(daily_entry=entry)
        response = self.api.post('/api/station/prices/', {'product_type':'PMS', 'kind':'landing', 'amount':'1', 'effective_from':'2026-01-01'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ProductPrice.objects.exists())
        response = self.api.post('/api/station/product-reconciliation/', {'product_type':'PMS', 'effective_from':'2026-01-01'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ProductReconciliationSettings.objects.exists())

    def test_price_lookup_boundaries_and_missing_cost(self):
        self.assertIsNone(get_product_settings(self.station, 'PMS', date(2026, 1, 1)))
        self.api.post('/api/station/prices/', {'product_type':'PMS', 'kind':'selling', 'amount':'200', 'effective_from':'2026-01-01'}, format='json')
        self.assertIsNone(get_product_settings(self.station, 'PMS', date(2026, 1, 2)))
        self.api.post('/api/station/prices/', {'product_type':'PMS', 'kind':'landing', 'amount':'100', 'effective_from':'2026-01-02'}, format='json')
        self.assertIsNone(get_product_settings(self.station, 'PMS', date(2026, 1, 1)))
        selected = get_product_settings(self.station, 'PMS', date(2026, 1, 2))
        self.assertEqual((selected.selling_price, selected.landing_cost), (Decimal('200'), Decimal('100')))

    def test_mapping_validation_and_historical_delete_protection(self):
        other_product = Tank.objects.create(station=self.station, label='Diesel', product_type='AGO')
        response = self.api.post('/api/station/equipment/pumps/', {'label':'Mismatch', 'product_type':'PMS', 'tank':other_product.id}, format='json')
        self.assertEqual(response.status_code, 400)
        response = self.api.post('/api/station/equipment/pumps/', {'label':'P1', 'product_type':'PMS', 'tank':self.tank.id}, format='json')
        pump = Pump.objects.get(pk=response.data['id'])
        with self.assertRaises(ProtectedError):
            self.tank.delete()
        with self.assertRaises(ProtectedError):
            pump.delete()

    def test_mapping_revisions_and_failed_same_day_change_roll_back(self):
        second = Tank.objects.create(station=self.station, label='T2', product_type='PMS')
        third = Tank.objects.create(station=self.station, label='T3', product_type='PMS')
        with patch('daily_ops.api.foundation.timezone.localdate', return_value=date(2026, 1, 1)):
            response = self.api.post('/api/station/equipment/pumps/', {'label':'P1', 'product_type':'PMS', 'tank':self.tank.id}, format='json')
        pump = Pump.objects.get(pk=response.data['id'])
        original_mapping = PumpTankMapping.objects.get(pump=pump)
        with patch('daily_ops.api.foundation.timezone.localdate', return_value=date(2026, 1, 2)):
            response = self.api.patch(f'/api/station/equipment/pumps/{pump.id}/', {'tank':second.id, 'mapping_expected_revision':original_mapping.id}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            response = self.api.patch(f'/api/station/equipment/pumps/{pump.id}/', {'tank':third.id}, format='json')
            self.assertEqual(response.status_code, 400)
        pump.refresh_from_db()
        self.assertEqual(pump.tank_id, second.id)
        self.assertEqual(list(PumpTankMapping.objects.filter(pump=pump).order_by('effective_from').values_list('tank_id', flat=True)), [self.tank.id, second.id])

    def test_multiple_pumps_share_one_tank(self):
        for label in ('P1', 'P2'):
            response = self.api.post('/api/station/equipment/pumps/', {'label':label, 'product_type':'PMS', 'tank':self.tank.id}, format='json')
            self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Pump.objects.filter(tank=self.tank).count(), 2)

    def test_failed_mapping_write_rolls_back_pump(self):
        with patch('daily_ops.api.foundation.PumpTankMapping.objects.create', side_effect=IntegrityError('simulated failure')):
            response = self.api.post('/api/station/equipment/pumps/', {'label':'P1', 'product_type':'PMS', 'tank':self.tank.id}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Pump.objects.filter(label='P1').exists())

    def test_cross_station_opening_and_reading_correction_reason(self):
        foreign = Tank.objects.create(station=self.other, label='Other', product_type='PMS')
        response = self.api.post('/api/station/openings/', {'tank':foreign.id, 'trading_date':'2026-01-01', 'reading':'10'}, format='json')
        self.assertEqual(response.status_code, 400)
        payload = {'tank':self.tank.id, 'trading_date':'2026-01-01', 'reading':'10'}
        self.assertEqual(self.api.post('/api/station/openings/', payload, format='json').status_code, 201)
        payload['reading'] = '11'
        self.assertEqual(self.api.post('/api/station/openings/', payload, format='json').status_code, 400)
        self.assertEqual(VerifiedOpening.objects.count(), 1)

    def test_result_blocks_price_correction_and_replay_is_safe(self):
        payload = {'product_type':'PMS', 'kind':'selling', 'amount':'200', 'effective_from':'2026-01-01'}
        original = self.api.post('/api/station/prices/', payload, format='json')
        self.assertEqual(original.status_code, 201)
        entry = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-01-02', status='submitted')
        DailyResult.objects.create(daily_entry=entry)
        self.assertEqual(self.api.post('/api/station/prices/', payload, format='json').status_code, 200)
        payload.update(amount='300', reason='correction')
        self.assertEqual(self.api.post('/api/station/prices/', payload, format='json').status_code, 400)
        self.assertEqual(ProductPrice.objects.get().amount, Decimal('200'))

    def test_configuration_admin_is_station_scoped_and_read_only(self):
        foreign = Tank.objects.create(station=self.other, label='Private', product_type='AGO')
        request = RequestFactory().get('/admin/')
        request.user = self.owner
        view = admin.site._registry[Tank]
        self.assertFalse(view.has_add_permission(request))
        self.assertFalse(view.has_change_permission(request, self.tank))
        self.assertFalse(view.has_delete_permission(request, self.tank))
        self.assertNotIn(foreign, view.get_queryset(request))

    def test_reconciliation_history_and_station_scope(self):
        self.api.post('/api/station/product-reconciliation/', {'product_type':'PMS', 'effective_from':'2026-01-01'}, format='json')
        self.api.post('/api/station/product-reconciliation/', {'product_type':'PMS', 'effective_from':'2026-02-01', 'physical_tolerance':'3'}, format='json')
        before = self.api.get('/api/station/product-reconciliation/', {'product_type':'PMS', 'date':'2026-01-31'})
        after = self.api.get('/api/station/product-reconciliation/', {'product_type':'PMS', 'date':'2026-02-01'})
        self.assertEqual(len(before.data), 1)
        self.assertEqual(after.data[0]['physical_tolerance'], '3.0000')
        other_owner = User.objects.create_user(username='otherowner', station=self.other, role=User.Role.OWNER)
        self.api.force_authenticate(other_owner)
        self.assertEqual(self.api.get('/api/station/product-reconciliation/').data, [])

    def test_invalid_filters_capacity_and_negative_opening_are_rejected(self):
        self.assertEqual(self.api.get('/api/station/prices/', {'date': '2026-02-30'}).status_code, 400)
        self.assertEqual(self.api.get('/api/station/openings/', {'tank': 'not-a-number'}).status_code, 400)
        response = self.api.post('/api/station/equipment/tanks/', {'label':'T2', 'product_type':'PMS', 'capacity':'100', 'low_stock_threshold':'101'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Tank.objects.filter(label='T2').exists())
        response = self.api.post('/api/station/openings/', {'tank':self.tank.id, 'trading_date':'2026-01-01', 'reading':'-1'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(VerifiedOpening.objects.exists())

    def test_database_rejects_duplicate_identifier(self):
        Tank.objects.create(station=self.station, label='New', identifier='unique', product_type='PMS')
        with self.assertRaises(IntegrityError), transaction.atomic():
            Tank.objects.create(station=self.station, label='Other', identifier='unique', product_type='AGO')

    def test_direct_model_rejects_cross_station_mapping_and_invalid_parent(self):
        foreign = Tank.objects.create(station=self.other, label='Foreign', product_type='AGO')
        pump = Pump(station=self.station, label='Unsafe', product_type='PMS', tank=foreign)
        with self.assertRaises(DjangoValidationError):
            pump.save()
        pump = Pump.objects.create(station=self.station, label='Inactive', product_type='PMS', active=False)
        with self.assertRaises(DjangoValidationError):
            Nozzle.objects.create(pump=pump, label='N1')

    def test_owner_can_resolve_legacy_identifier_without_renaming(self):
        duplicate = Tank.objects.create(station=self.station, label='T1', product_type='PMS')
        response = self.api.patch(f'/api/station/equipment/tanks/{self.tank.id}/', {'identifier':'legacy-1'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        response = self.api.patch(f'/api/station/equipment/tanks/{duplicate.id}/', {'identifier':'legacy-1'}, format='json')
        self.assertEqual(response.status_code, 400)
        response = self.api.patch(f'/api/station/equipment/tanks/{duplicate.id}/', {'identifier':'legacy-2'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)


class LegacyMigrationTests(TransactionTestCase):
    """Exercise the migration against an isolated test database with old-schema data."""
    migrate_from = [('daily_ops', '0015_separate_reconciliation_tolerances')]
    migrate_to = [('daily_ops', '0022_invalidate_existing_stale_results')]

    def test_legacy_records_survive(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old = executor.loader.project_state(self.migrate_from).apps
        station = old.get_model('daily_ops', 'Station').objects.create(name='Legacy')
        user = old.get_model('daily_ops', 'User').objects.create(username='legacy', station_id=station.id)
        pump = old.get_model('daily_ops', 'Pump').objects.create(station_id=station.id, label='Old pump', product_type='PMS')
        tank = old.get_model('daily_ops', 'Tank').objects.create(station_id=station.id, label='Old tank', product_type='PMS')
        entry = old.get_model('daily_ops', 'DailyEntry').objects.create(station_id=station.id, manager_id=user.id, entry_date='2026-01-01', status='submitted')
        old.get_model('daily_ops', 'PumpReading').objects.create(daily_entry_id=entry.id, pump_id=pump.id, closing_reading='42')
        old.get_model('daily_ops', 'TankReading').objects.create(daily_entry_id=entry.id, tank_id=tank.id, closing_reading='500')
        old.get_model('daily_ops', 'DailyResult').objects.create(daily_entry_id=entry.id, pump_volume='12')
        old.get_model('daily_ops', 'ProductSettings').objects.create(station_id=station.id, product_type='PMS', selling_price='123', landing_cost='100', effective_from='2025-01-01')
        old.get_model('daily_ops', 'ProductSettings').objects.create(station_id=station.id, product_type='PMS', selling_price='130', landing_cost='105', effective_from='2025-02-01')
        old.get_model('daily_ops', 'ReconciliationSettings').objects.create(station_id=station.id, adjustment_divisor='20', adjustment_factor='.85', physical_tolerance='5', adjustment_tolerance='.05', effective_from='2025-01-01')
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_to)
        new = executor.loader.project_state(self.migrate_to).apps
        self.assertEqual(new.get_model('daily_ops', 'PumpReading').objects.get().closing_reading, Decimal('42'))
        self.assertEqual(new.get_model('daily_ops', 'TankReading').objects.get().closing_reading, Decimal('500'))
        self.assertIsNone(new.get_model('daily_ops', 'Pump').objects.get(pk=pump.id).tank_id)
        self.assertEqual(new.get_model('daily_ops', 'Nozzle').objects.count(), 0)
        self.assertEqual(new.get_model('daily_ops', 'ProductPrice').objects.count(), 4)
        self.assertEqual(new.get_model('daily_ops', 'DailyResult').objects.get().pump_volume, Decimal('12'))
        self.assertEqual(new.get_model('daily_ops', 'ReconciliationSettings').objects.get().physical_tolerance, Decimal('5'))
        self.assertEqual(new.get_model('daily_ops', 'ProductReconciliationSettings').objects.count(), 0)

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_invalid_legacy_price_is_preserved_and_not_copied(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old = executor.loader.project_state(self.migrate_from).apps
        station = old.get_model('daily_ops', 'Station').objects.create(name='Legacy invalid')
        old.get_model('daily_ops', 'ProductSettings').objects.create(station_id=station.id, product_type='PMS', selling_price='-1', landing_cost='10', effective_from='2025-01-01')
        output = StringIO()
        call_command('audit_legacy_prices', stdout=output)
        self.assertIn('Rows requiring review: 1', output.getvalue())
        executor = MigrationExecutor(connection)
        with self.assertWarns(RuntimeWarning):
            executor.migrate(self.migrate_to)
        apps = executor.loader.project_state(self.migrate_to).apps
        legacy = apps.get_model('daily_ops', 'ProductSettings').objects.get(station_id=station.id)
        self.assertEqual(legacy.selling_price, Decimal('-1'))
        prices = apps.get_model('daily_ops', 'ProductPrice').objects.filter(station_id=station.id)
        self.assertEqual(list(prices.values_list('kind', 'amount')), [('landing', Decimal('10'))])
