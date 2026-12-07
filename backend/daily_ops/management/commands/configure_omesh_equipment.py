"""One-time, repeatable conversion of the confirmed Omesh legacy meter register."""
import json
from datetime import date
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction, connection
from daily_ops.models import Station, User, Pump, Tank, Nozzle, PumpTankMapping, StageRevision, ReconciliationSettings, ProductReconciliationSettings
from daily_ops.services.stages import capture_equipment_snapshot

# Each legacy Pump was a single cumulative meter (now explicitly a nozzle).
LAYOUT = (
    ('PMS Pump 1', 'PMS', 'Pit 1', ('Pump 1', 'Pump 2')),
    ('PMS Pump 2', 'PMS', 'Pit 2', ('Pump 3', 'Pump 4')),
    ('PMS Pump 3', 'PMS', 'Pit 2', ('Pump 5', 'Pump 6')),
    ('AGO Pump', 'AGO', 'Pit 3', ('AGO Pump 1', 'AGO Pump 2')),
)


class Command(BaseCommand):
    help = 'Configure owner-confirmed Omesh equipment; dry-run unless --apply is supplied.'

    def add_arguments(self, parser):
        parser.add_argument('--station', type=int, required=True)
        parser.add_argument('--actor', required=True)
        parser.add_argument('--effective-from', type=date.fromisoformat, required=True)
        parser.add_argument('--apply', action='store_true')

    @transaction.atomic
    def handle(self, *args, **options):
        station = Station.objects.select_for_update().get(pk=options['station'])
        if station.name != 'Omesh':
            raise CommandError('This confirmed layout applies only to Omesh.')
        actor = User.objects.get(username=options['actor'], station=station, role='owner', is_active=True)
        day = options['effective_from']
        reason = 'Owner-confirmed layout, 7 December 2026: legacy pump records are individual nozzle meters.'
        if StageRevision.objects.filter(day__station=station, day__trading_date__gte=day).exists():
            raise CommandError('Existing stage revisions require an explicit equipment review before conversion.')
        report = []
        for label, product, tank_label, legacy_labels in LAYOUT:
            tank = Tank.objects.get(station=station, label=tank_label, product_type=product, active=True)
            old = [Pump.objects.get(station=station, label=name, product_type=product) for name in legacy_labels]
            identifier = 'confirmed-' + label.lower().replace(' ', '-')
            pump = Pump.objects.filter(station=station, identifier=identifier).first()
            if pump and (pump.label != label or pump.product_type != product or pump.tank_id != tank.pk):
                raise CommandError('Existing physical pump conflicts with the confirmed layout.')
            if not pump:
                pump = Pump(station=station, label=label, identifier=identifier, product_type=product, tank=tank)
                pump._mapping_authorized = True
                pump.save()
            mapping, created = PumpTankMapping.objects.get_or_create(pump=pump, effective_from=day, is_current=True,
                defaults={'tank': tank, 'recorded_by': actor, 'reason': reason})
            if mapping.tank_id != tank.pk:
                raise CommandError('Existing dated mapping conflicts with the confirmed tank.')
            for number, legacy in enumerate(old, 1):
                if legacy.nozzles.exists() or legacy.mapping_history.exists():
                    raise CommandError('A legacy meter already has nozzle/mapping data; review it before conversion.')
                nozzle, _ = Nozzle.objects.get_or_create(pump=pump, label=f'Nozzle {number} (legacy {legacy.label})')
                if not nozzle.active:
                    raise CommandError('A configured nozzle is inactive; owner review is required.')
                report.append({'physical_pump': pump.label, 'tank': tank.label, 'nozzle': nozzle.label,
                               'legacy_pump_id': legacy.pk, 'legacy_readings_preserved': legacy.readings.count()})
                # Do not repoint, rename or delete legacy readings or evidence.
                legacy.active = False
                legacy.save(update_fields=['active'])
        if Pump.objects.filter(station=station, active=True).count() != 4 or Nozzle.objects.filter(pump__station=station, active=True).count() != 8:
            raise CommandError('Unexpected equipment outside the confirmed four-pump/eight-nozzle layout.')
        # Preserve existing station calculation settings for both product versions.
        # adjustment_tolerance was unused in the old calculation; keep the upgrade's
        # explicit calibration-rate tolerance default rather than reinterpret it.
        for previous in ReconciliationSettings.objects.filter(station=station):
            if previous.adjustment_divisor <= 0:
                raise CommandError('Existing reconciliation divisor needs owner review.')
            columns = {column.name for column in connection.introspection.get_table_description(connection.cursor(), 'daily_ops_reconciliationsettings')}
            financial = ProductReconciliationSettings._meta.get_field('financial_tolerance').get_default()
            if 'financial_tolerance' in columns:
                with connection.cursor() as cursor:
                    cursor.execute('SELECT financial_tolerance FROM daily_ops_reconciliationsettings WHERE id = %s', [previous.pk])
                    financial = cursor.fetchone()[0]
            for product in ('PMS', 'AGO'):
                settings, created = ProductReconciliationSettings.objects.get_or_create(
                    station=station, product_type=product, effective_from=previous.effective_from,
                    defaults={'calibration_rate': previous.adjustment_factor / previous.adjustment_divisor,
                              'physical_tolerance': previous.physical_tolerance,
                              'financial_tolerance': financial, 'created_by': actor})
                settings.full_clean()
        if not station.equipment_snapshots.filter(effective_from=day).exists():
            capture_equipment_snapshot(station, actor, day)
        self.stdout.write(json.dumps({'applied': options['apply'], 'effective_from':str(day), 'equipment':report}, indent=2))
        if not options['apply']:
            transaction.set_rollback(True)
