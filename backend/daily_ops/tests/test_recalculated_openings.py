from datetime import date
from decimal import Decimal
from django.test import TestCase
from django.utils import timezone
from daily_ops.models import TradingDay, StageRevision, StageReading
from daily_ops.services.physical import calculate_day
from daily_ops.services.stages import invalidate_after_revision
from daily_ops.tests import test_physical


class RecalculatedOpeningTests(TestCase):
    setUp = test_physical.PhysicalTests.setUp

    def test_historical_correction_derives_new_openings_without_mutating_facts(self):
        later_day=TradingDay.objects.create(station=self.station,trading_date=date(2026,1,2))
        later=StageRevision.objects.create(day=later_day,stage='operational',status='submitted',created_by=self.user,submitted_by=self.user,submitted_at=timezone.now(),equipment_snapshot=self.rev.equipment_snapshot)
        nozzle=StageReading.objects.create(revision=later,nozzle=self.nozzle,opening=self.nr.closing,closing=120,opening_source=self.nr,mapping=self.mapping)
        tank=StageReading.objects.create(revision=later,tank=self.tank,opening=self.tr.closing,closing=880,opening_source=self.tr)
        old,_=calculate_day(self.station,later_day.trading_date,self.user)
        corrected=StageRevision.objects.create(day=self.day,stage='operational',status='submitted',created_by=self.user,submitted_by=self.user,submitted_at=timezone.now(),previous_revision=self.rev,equipment_snapshot=self.rev.equipment_snapshot,correction_reason='Correct readings')
        corrected_nozzle=StageReading.objects.create(revision=corrected,nozzle=self.nozzle,opening=0,closing=110,mapping=self.mapping)
        corrected_tank=StageReading.objects.create(revision=corrected,tank=self.tank,opening=1000,closing=895)
        invalidate_after_revision(corrected)
        new,_=calculate_day(self.station,later_day.trading_date,self.user)
        self.assertNotEqual(old.id,new.id)
        self.assertEqual(Decimal(new.payload['nozzles'][0]['opening']),110)
        self.assertEqual(new.payload['nozzles'][0]['opening_source'],corrected_nozzle.id)
        self.assertEqual(new.payload['tank_groups'][0]['opening_source'],corrected_tank.id)
        self.assertTrue(new.payload['tank_groups'][0]['opening_derived'])
        nozzle.refresh_from_db(); tank.refresh_from_db(); old.refresh_from_db()
        self.assertEqual(nozzle.opening,Decimal('104.25')); self.assertEqual(nozzle.opening_source_id,self.nr.id)
        self.assertEqual(tank.opening,Decimal('900')); self.assertEqual(tank.opening_source_id,self.tr.id)
        self.assertFalse(old.current); self.assertEqual(Decimal(old.payload['nozzles'][0]['opening']),Decimal('104.25'))
        self.assertEqual(calculate_day(self.station,later_day.trading_date,self.user)[0].id,new.id)

    def test_unreviewed_prior_revision_does_not_supply_an_opening(self):
        later_day=TradingDay.objects.create(station=self.station,trading_date=date(2026,1,2))
        later=StageRevision.objects.create(day=later_day,stage='operational',status='submitted',created_by=self.user,submitted_by=self.user,submitted_at=timezone.now(),equipment_snapshot=self.rev.equipment_snapshot)
        StageReading.objects.create(revision=later,nozzle=self.nozzle,opening=self.nr.closing,closing=120,opening_source=self.nr,mapping=self.mapping)
        StageReading.objects.create(revision=later,tank=self.tank,opening=self.tr.closing,closing=880,opening_source=self.tr)
        corrected=StageRevision.objects.create(day=self.day,stage='operational',status='submitted',created_by=self.user,submitted_by=self.user,submitted_at=timezone.now(),previous_revision=self.rev,equipment_snapshot=self.rev.equipment_snapshot,correction_reason='Review needed',needs_equipment_review=True)
        StageReading.objects.create(revision=corrected,nozzle=self.nozzle,opening=0,closing=110,mapping=self.mapping)
        StageReading.objects.create(revision=corrected,tank=self.tank,opening=1000,closing=895)
        invalidate_after_revision(corrected)
        new,_=calculate_day(self.station,later_day.trading_date,self.user)
        self.assertEqual(new.status,'incomplete')
        self.assertIsNone(new.payload['nozzles'][0]['opening'])
        self.assertIsNone(new.payload['tank_groups'][0]['sales_related_tank_volume'])
