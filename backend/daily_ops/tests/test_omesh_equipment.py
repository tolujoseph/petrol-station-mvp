import io
from django.core.management import call_command
from django.test import TestCase
from daily_ops.models import Station, User, Pump, Tank, Nozzle, PumpTankMapping, DailyEntry, PumpReading, PumpReadingEvidence, EquipmentSnapshot, ReconciliationSettings, ProductReconciliationSettings
from daily_ops.management.commands.configure_omesh_equipment import LAYOUT


class OmeshEquipmentTests(TestCase):
    def setUp(self):
        self.station = Station.objects.create(name='Omesh')
        self.owner = User.objects.create_user(username='omesh-owner', station=self.station, role='owner')
        for label, product in [('Pit 1','PMS'),('Pit 2','PMS'),('Pit 3','AGO')]:
            Tank.objects.create(station=self.station, label=label, product_type=product)
        for _, product, _, legacy in LAYOUT:
            for label in legacy:
                Pump.objects.create(station=self.station, label=label, product_type=product)
        ReconciliationSettings.objects.create(station=self.station,effective_from='2025-11-06',physical_tolerance=120)
        entry = DailyEntry.objects.create(station=self.station, manager=self.owner, entry_date='2026-12-06',status='submitted')
        self.reading = PumpReading.objects.create(daily_entry=entry,pump=Pump.objects.get(label='Pump 1'),closing_reading='12345.67')
        self.evidence = PumpReadingEvidence.objects.create(pump_reading=self.reading,image='historical/photo.jpg',uploaded_by=self.owner)

    def configure(self, apply=False):
        call_command('configure_omesh_equipment',station=self.station.pk,actor=self.owner.username,effective_from=__import__('datetime').date(2026,12,7),apply=apply,stdout=io.StringIO())

    def test_dry_run_does_not_change_equipment(self):
        self.configure()
        self.assertEqual(Pump.objects.filter(active=True).count(),8)
        self.assertFalse(Nozzle.objects.exists())
        self.assertFalse(EquipmentSnapshot.objects.exists())

    def test_conversion_is_repeatable_and_keeps_original_readings_and_evidence(self):
        before = (self.reading.pump_id,self.reading.closing_reading,self.evidence.image.name)
        self.configure(True); self.configure(True)
        self.assertEqual(Pump.objects.filter(active=True).count(),4)
        self.assertEqual(Pump.objects.filter(active=False).count(),8)
        self.assertEqual(Nozzle.objects.filter(active=True).count(),8)
        self.assertEqual(PumpTankMapping.objects.count(),4)
        self.assertEqual(EquipmentSnapshot.objects.count(),1)
        self.assertEqual(Tank.objects.filter(capacity__isnull=True).count(),3)
        self.assertEqual(ProductReconciliationSettings.objects.count(),2)
        for settings in ProductReconciliationSettings.objects.all():
            self.assertEqual(str(settings.calibration_rate), '0.042500')
            self.assertEqual(settings.physical_tolerance, 120)
        for label, _, tank_label, legacy in LAYOUT:
            pump=Pump.objects.get(label=label)
            self.assertEqual(pump.tank.label,tank_label)
            self.assertEqual(pump.nozzles.count(),2)
            for label in legacy:
                self.assertTrue(pump.nozzles.filter(label__contains=f'legacy {label}').exists())
        self.reading.refresh_from_db();self.evidence.refresh_from_db()
        self.assertEqual((self.reading.pump_id,str(self.reading.closing_reading),self.evidence.image.name),(before[0],str(before[1]),before[2]))
