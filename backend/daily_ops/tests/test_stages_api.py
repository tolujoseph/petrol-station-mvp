from io import BytesIO
from PIL import Image
import tempfile
import uuid
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from daily_ops.tests.answers import answer
from daily_ops.models import (DailyEntry, DailyResult, EquipmentSnapshot, Nozzle, Pump, PumpTankMapping, StageEvidence,
                              StageReading, StageRevision, Station, Tank, User, VerifiedOpening)

buffer = BytesIO()
Image.new('RGB', (1, 1), 'red').save(buffer, format='PNG')
PNG = buffer.getvalue()


class StageAPITests(TestCase):
    def setUp(self):
        self.media = tempfile.TemporaryDirectory()
        self.override = override_settings(MEDIA_ROOT=self.media.name)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.addCleanup(self.media.cleanup)
        self.station = Station.objects.create(name='A')
        self.other = Station.objects.create(name='B')
        self.manager = User.objects.create_user(username='manager', station=self.station, role='manager')
        self.owner = User.objects.create_user(username='owner', station=self.station, role='owner')
        self.foreign = User.objects.create_user(username='foreign', station=self.other, role='owner')
        self.tank = Tank.objects.create(station=self.station, label='T', product_type='PMS')
        self.pump = Pump.objects.create(station=self.station, label='P', product_type='PMS')
        self.nozzle = Nozzle.objects.create(pump=self.pump, label='N')
        self.mapping = PumpTankMapping.objects.create(pump=self.pump, tank=self.tank, effective_from='2026-01-01', recorded_by=self.owner)
        EquipmentSnapshot.objects.create(station=self.station, effective_from='2026-01-01', recorded_by=self.owner, nozzle_ids=[self.nozzle.id], tank_ids=[self.tank.id])
        self.api = APIClient()
        self.api.force_authenticate(self.manager)

    def create(self, day='2026-02-01', stage='operational', **extra):
        response = self.api.post(f'/api/trading-days/{day}/{stage}/draft/', extra, format='json')
        self.assertIn(response.status_code, (200, 201), response.data)
        return response.data

    def patch(self, rev, **facts):
        response = self.api.patch(f'/api/stage-revisions/{rev["id"]}/', {'expected_version': rev['version'], **facts}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def upload(self, rev, reading, key=None):
        response = self.api.post(f'/api/stage-revisions/{rev["id"]}/evidence/', {'reading': str(reading), 'reading_revision': next(row['closing_revision'] for row in rev['readings'] if row['id'] == reading), 'idempotency_key': str(key or uuid.uuid4()), 'image': SimpleUploadedFile('a.png', PNG, content_type='image/png')}, format='multipart')
        self.assertIn(response.status_code, (200, 201), response.data)
        return response.data

    def submit(self, rev):
        rev = answer(self.api, rev)
        response = self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/', {'expected_version': rev['version']}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def operational(self, day, nozzle='100', tank='1000'):
        rev = self.create(day)
        rev = self.patch(rev, readings=[{'nozzle': self.nozzle.id, 'closing': nozzle}, {'tank': self.tank.id, 'closing': tank}])
        for reading in rev['readings']:
            self.upload(rev, reading['id'])
        return self.submit(rev)

    def test_independent_stages_evidence_and_opening_inheritance(self):
        VerifiedOpening.objects.create(nozzle=self.nozzle, trading_date='2026-02-01', reading='0', verified_by=self.owner)
        first = self.operational('2026-02-01')
        nr = next(x for x in first['readings'] if x['nozzle'])
        tr = next(x for x in first['readings'] if x['tank'])
        self.assertEqual(nr['opening'], '0.00')
        self.assertIsNone(tr['opening'])
        self.assertEqual(nr['mapping'], self.mapping.pk)
        later = self.operational('2026-02-03', nozzle='110', tank='990')
        nr2 = next(x for x in later['readings'] if x['nozzle'])
        self.assertEqual(nr2['opening'], '100.00')
        self.assertTrue(nr2['opening_gap'])
        self.assertEqual(nr2['opening_source'], nr['id'])
        fin = self.create('2026-02-01', 'financial')
        fin = self.patch(fin, financial_facts=[{'classification':'gross_cash_sales', 'amount':'25'}, {'classification':'actual_remaining_cash', 'amount':'4'}, {'classification':'pos_sales', 'amount':'7'}, {'classification':'sales_transfer', 'amount':'3'}, {'classification':'internal_transfer', 'amount':'100'}])
        fin = self.submit(fin)
        self.assertEqual(len(fin['financial_facts']), 5)
        self.assertEqual(self.api.get('/api/trading-days/2026-02-01/').data['stages']['financial']['state'], 'submitted')
        self.api.force_authenticate(self.owner)
        report = self.api.get('/api/reports/daily-results/', {'date':'2026-02-01'}).data
        self.api.force_authenticate(self.manager)
        self.assertFalse(report['completeness']['totals_complete'])
        self.assertEqual(report['completeness']['unavailable_calculation_days'], 1)
        self.assertEqual(report['completeness']['unavailable_calculations'][0]['stage_revisions'], {'operational':first['id'], 'financial':fin['id']})
        self.assertEqual(report['results'], [])
        evidence_id = nr['evidence'][0]
        self.api.force_authenticate(self.owner)
        self.assertEqual(self.api.get(f'/api/stage-evidence/{evidence_id}/').status_code, 200)
        self.api.force_authenticate(self.foreign)
        self.assertEqual(self.api.get(f'/api/stage-evidence/{evidence_id}/').status_code, 404)
        self.assertEqual(self.api.get(f'/api/stage-revisions/{first["id"]}/').status_code, 404)

    def test_required_photos_and_stale_edits_preserve_draft(self):
        rev = self.create()
        rev = self.patch(rev, confirmed_none=['deliveries'], readings=[{'tank':self.tank.id, 'closing':'2'}])
        self.assertEqual(self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/', {'expected_version': rev['version']}, format='json').status_code, 400)
        rev = self.patch(rev, readings=[{'tank':self.tank.id, 'closing':'2'}, {'nozzle':self.nozzle.id, 'closing':'3'}])
        self.assertEqual(self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/', {'expected_version': rev['version']}, format='json').status_code, 400)
        self.assertEqual(StageRevision.objects.get(pk=rev['id']).status, 'draft')
        self.assertEqual(self.api.patch(f'/api/stage-revisions/{rev["id"]}/', {'expected_version':1, 'notes':'stale'}, format='json').status_code, 400)

    def test_revision_history_and_transactional_invalidation(self):
        first = self.operational('2026-02-01')
        entry = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-02-03', status='submitted', submitted_at=timezone.now(), calculation_status='available')
        result = DailyResult.objects.create(daily_entry=entry, pump_volume=10)
        correction = self.create('2026-02-01', reason='Corrected', expected_official_revision=first['id'])
        self.assertEqual(self.api.get('/api/trading-days/2026-02-01/operational/official/').data['id'], first['id'])
        correction = self.patch(correction, readings=[{'nozzle':self.nozzle.id,'closing':'105'}, {'tank':self.tank.id,'closing':'1000'}])
        for reading in correction['readings']:
            self.upload(correction, reading['id'])
        correction = answer(self.api, correction)
        with patch('daily_ops.api.stages.invalidate_after_revision', side_effect=RuntimeError('invalidation failed')):
            with self.assertRaises(RuntimeError):
                self.api.post(f'/api/stage-revisions/{correction["id"]}/submit/', {'expected_version':correction['version']}, format='json')
        entry.refresh_from_db()
        self.assertEqual(entry.calculation_status, 'available')
        self.assertEqual(StageRevision.objects.get(pk=correction['id']).status, 'draft')
        self.submit(correction)
        entry.refresh_from_db()
        self.assertEqual(entry.calculation_status, 'unavailable')
        self.assertEqual(DailyResult.objects.get(pk=result.id).pump_volume, Decimal('10'))
        self.assertEqual(self.api.get('/api/trading-days/2026-02-01/operational/official/').data['id'], correction['id'])
        self.assertEqual(self.api.patch(f'/api/stage-revisions/{first["id"]}/', {'expected_version':first['version'], 'notes':'changed'}, format='json').status_code, 400)
        self.assertEqual(len(self.api.get('/api/trading-days/2026-02-01/operational/history/').data), 2)

    def test_reading_setup_previews_openings_without_writing_a_draft(self):
        from daily_ops.models import VerifiedOpening

        revision = self.create(day='2026-01-30')
        revision = self.patch(revision, readings=[
            {'nozzle': self.nozzle.id, 'closing': '100'}, {'tank': self.tank.id, 'closing': '200'},
        ])
        for row in revision['readings']:
            self.upload(revision, row['id'])
        self.submit(revision)
        target = self.create()
        target = self.patch(target, readings=[
            {'nozzle': self.nozzle.id, 'closing': '120'}, {'tank': self.tank.id, 'closing': '250'},
        ])
        response = self.api.get('/api/trading-days/2026-02-01/reading-setup/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['equipment_confirmed'])
        self.assertEqual(response.data['openings'], [
            {'nozzle': self.nozzle.id, 'opening': '100.00', 'gap': True},
            {'tank': self.tank.id, 'opening': '200.00', 'gap': True},
        ])
        self.assertEqual(self.api.get(f'/api/stage-revisions/{target["id"]}/').data['readings'], target['readings'])
        VerifiedOpening.objects.create(tank=self.tank, trading_date='2026-01-29', reading=0,
                                       verified_by=self.owner, reason='Verified reading')
        earlier = self.api.get('/api/trading-days/2026-01-29/reading-setup/').data
        self.assertIn({'tank': self.tank.id, 'opening': '0.00', 'gap': False}, earlier['openings'])
        self.assertIn({'nozzle': self.nozzle.id, 'opening': None, 'gap': False}, earlier['openings'])

    def test_evidence_retry_and_failed_storage(self):
        rev = self.create()
        rev = self.patch(rev, readings=[{'nozzle':self.nozzle.id, 'closing':'1'}])
        key = uuid.uuid4()
        a = self.upload(rev, rev['readings'][0]['id'], key)
        b = self.upload(rev, rev['readings'][0]['id'], key)
        self.assertEqual(a['id'], b['id'])
        self.assertTrue(b['replayed'])
        self.assertEqual(StageEvidence.objects.count(), 1)
        with patch('django.core.files.storage.filesystem.FileSystemStorage._save', side_effect=OSError('disk failure')):
            response = self.api.post(f'/api/stage-revisions/{rev["id"]}/evidence/', {'reading':str(rev['readings'][0]['id']), 'reading_revision':rev['readings'][0]['closing_revision'], 'idempotency_key':str(uuid.uuid4()), 'image':SimpleUploadedFile('a.png', PNG, content_type='image/png')}, format='multipart')
            self.assertEqual(response.status_code, 503)
        self.assertEqual(StageEvidence.objects.count(), 1)

    def test_multiple_deliveries_and_classifications_are_preserved(self):
        rev = self.create()
        rev = self.patch(rev, readings=[{'nozzle':self.nozzle.pk, 'closing':'0'}, {'tank':self.tank.pk, 'closing':'0'}],
                         deliveries=[{'tank':self.tank.pk, 'delivery_date':'2026-02-01', 'purchased':'100', 'received':'95'},
                                     {'tank':self.tank.pk, 'delivery_date':'2026-02-01', 'purchased':'20', 'received':'21'}],
                         movements=[{'tank':self.tank.pk, 'kind':'return', 'quantity':'3', 'through_nozzle':True},
                                    {'tank':self.tank.pk, 'kind':'generator', 'quantity':'4', 'through_nozzle':False}])
        self.assertEqual(len(rev['deliveries']), 2)
        self.assertEqual(rev['deliveries'][0]['purchased'], '100.00')
        self.assertEqual(rev['deliveries'][0]['received'], '95.00')
        evidence = self.api.post(f'/api/stage-revisions/{rev["id"]}/evidence/', {'delivery': str(rev['deliveries'][0]['id']), 'idempotency_key':str(uuid.uuid4()), 'image':SimpleUploadedFile('invoice.pdf', b'%PDF-1.4 document', content_type='application/pdf')}, format='multipart')
        self.assertEqual(evidence.status_code, 201, evidence.data)
        for reading in rev['readings']:
            self.upload(rev, reading['id'])
        submitted = self.submit(rev)
        self.assertEqual(len(submitted['movements']), 2)
        self.assertEqual(submitted['evidence'][0]['delivery_id'], rev['deliveries'][0]['id'])

    def test_legacy_tank_opening_and_report_supersession(self):
        from daily_ops.models import TankReading
        legacy = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-01-31', status='submitted', submitted_at=timezone.now(), calculation_status='available')
        reading = TankReading.objects.create(daily_entry=legacy, tank=self.tank, closing_reading='20')
        day = self.operational('2026-02-01', tank='19')
        tank_reading = next(r for r in day['readings'] if r['tank'])
        self.assertEqual(tank_reading['opening'], '20.00')
        self.assertEqual(tank_reading['legacy_tank_reading'], reading.id)
        self.assertFalse(tank_reading['opening_gap'])
        old_same_day = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-02-01', status='submitted', submitted_at=timezone.now(), calculation_status='available')
        DailyResult.objects.create(daily_entry=old_same_day, pump_volume='99')
        self.api.force_authenticate(self.owner)
        report = self.api.get('/api/reports/daily-results/', {'date':'2026-02-01'}).data
        self.api.force_authenticate(self.manager)
        self.assertEqual(report['results'], [])
        self.assertFalse(report['completeness']['totals_complete'])
        self.assertEqual(report['completeness']['submitted_trading_days'], 1)

    def test_historical_unknown_equipment_is_not_fabricated(self):
        from daily_ops.models import EquipmentSnapshot
        EquipmentSnapshot.objects.all().delete()
        rev = self.create()
        rev = self.patch(rev, confirmed_none=['deliveries'], readings=[{'nozzle':self.nozzle.pk, 'closing':'8'}])
        self.upload(rev, rev['readings'][0]['id'])
        response = self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/', {'expected_version':rev['version']}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(StageReading.objects.filter(revision_id=rev['id']).count(), 1)
        self.assertEqual(StageEvidence.objects.filter(revision_id=rev['id']).count(), 1)
        self.api.force_authenticate(self.owner)
        resolution = self.api.post('/api/trading-days/2026-02-01/equipment-resolution/', {'nozzle_ids':[self.nozzle.id], 'tank_ids':[self.tank.id], 'reason':'Verified station equipment records'}, format='json')
        self.assertEqual(resolution.status_code, 201, resolution.data)
        self.api.force_authenticate(self.manager)
        response = self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/', {'expected_version':rev['version']}, format='json')
        self.assertEqual(response.status_code, 400)
        rev = self.patch(rev, readings=[{'nozzle':self.nozzle.id, 'closing':'8'}, {'tank':self.tank.id, 'closing':'9'}])
        self.upload(rev, next(r['id'] for r in rev['readings'] if r['tank']))
        submitted = self.submit(rev)
        self.assertTrue(submitted['equipment_applicability_known'])
        self.assertEqual(submitted['equipment_resolution'], resolution.data['id'])

    def test_a_past_day_with_no_saved_list_uses_the_equipment_there_now(self):
        from daily_ops.models import EquipmentSnapshot
        EquipmentSnapshot.objects.all().delete()
        rev = self.patch(self.create(), confirmed_none=['deliveries'], readings=[{'nozzle': self.nozzle.pk, 'closing': '8'}, {'tank': self.tank.pk, 'closing': '9'}])
        for row in rev['readings']: self.upload(rev, row['id'])
        self.submit(rev)
        saved = EquipmentSnapshot.objects.get()
        self.assertEqual((saved.nozzle_ids, saved.tank_ids, saved.recorded_by), ([self.nozzle.pk], [self.tank.pk], self.manager))
        # Today's tank size is not claimed for a past day.
        self.assertEqual((saved.tank_capacities, saved.tank_thresholds), ({}, {}))

    def test_duplicate_submission_and_same_key_changed_evidence(self):
        rev = self.create()
        rev = self.patch(rev, readings=[{'nozzle':self.nozzle.pk, 'closing':'1'}, {'tank':self.tank.pk, 'closing':'2'}])
        key = uuid.uuid4()
        self.upload(rev, rev['readings'][0]['id'], key)
        other = self.api.post(f'/api/stage-revisions/{rev["id"]}/evidence/', {'reading':str(rev['readings'][1]['id']), 'reading_revision':rev['readings'][1]['closing_revision'], 'idempotency_key':str(key), 'image':SimpleUploadedFile('a.png', PNG, content_type='image/png')}, format='multipart')
        self.assertEqual(other.status_code, 400)
        self.upload(rev, rev['readings'][1]['id'])
        result = self.submit(rev)
        retry = self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/', {'expected_version':rev['version']}, format='json')
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.data['submitted_at'], result['submitted_at'])
        rejected = self.api.post(f'/api/stage-revisions/{rev["id"]}/evidence/', {'reading':str(rev['readings'][0]['id']), 'reading_revision':rev['readings'][0]['closing_revision'], 'idempotency_key':str(uuid.uuid4()), 'image':SimpleUploadedFile('a.png', PNG, content_type='image/png')}, format='multipart')
        self.assertEqual(rejected.status_code, 404)

    def test_database_failure_cleans_written_evidence(self):
        import os
        rev = self.create()
        rev = self.patch(rev, readings=[{'nozzle':self.nozzle.id, 'closing':'1'}])
        with patch('daily_ops.api.stages.StageEvidence.save', side_effect=RuntimeError('db failure')):
            with self.assertRaises(RuntimeError):
                self.upload(rev, rev['readings'][0]['id'])
        self.assertFalse(StageEvidence.objects.exists())
        self.assertEqual([name for _, _, files in os.walk(self.media.name) for name in files], [])

    def test_deadline_and_following_morning(self):
        from datetime import datetime, timezone as dt_timezone
        with patch('django.utils.timezone.now', return_value=datetime(2026, 2, 2, 10, 59, tzinfo=dt_timezone.utc)):
            response = self.api.get('/api/trading-days/2026-02-01/').data
            self.assertFalse(response['stages']['operational']['overdue'])
            fin = self.create('2026-02-01', 'financial')
            fin = self.patch(fin, financial_facts=[{'classification':'gross_cash_sales','amount':'0'}, {'classification':'actual_remaining_cash','amount':'0'}])
            submitted = self.submit(fin)
            self.assertFalse(submitted['late'])
        with patch('django.utils.timezone.now', return_value=datetime(2026, 2, 2, 11, 0, 1, tzinfo=dt_timezone.utc)):
            self.assertTrue(self.api.get('/api/trading-days/2026-02-01/').data['stages']['operational']['overdue'])
            operational = self.operational('2026-02-01')
            self.assertTrue(operational['late'])

    def test_historical_correction_marks_inherited_opening_stale(self):
        first = self.operational('2026-02-01', nozzle='100')
        second = self.operational('2026-02-02', nozzle='110')
        draft = self.create('2026-02-01', reason='correct meter', expected_official_revision=first['id'])
        draft = self.patch(draft, readings=[{'nozzle':self.nozzle.id,'closing':'105'}, {'tank':self.tank.id,'closing':'1000'}])
        for reading in draft['readings']:
            self.upload(draft, reading['id'])
        self.submit(draft)
        revised = self.api.get(f'/api/stage-revisions/{second["id"]}/').data
        nozzle = next(item for item in revised['readings'] if item['nozzle'])
        self.assertEqual(nozzle['opening'], '100.00')
        self.assertFalse(nozzle['opening_is_current'])
        self.assertIn('Invalidated', revised['calculation_reason'])

    def test_foreign_equipment_and_missing_values_are_rejected(self):
        foreign = Tank.objects.create(station=self.other, label='other tank', product_type='PMS')
        rev = self.create()
        response = self.api.patch(f'/api/stage-revisions/{rev["id"]}/', {'expected_version':rev['version'], 'readings':[{'tank':foreign.id, 'closing':'10'}]}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(StageReading.objects.filter(revision_id=rev['id']).exists())
        self.api.force_authenticate(self.foreign)
        self.assertEqual(self.api.get(f'/api/stage-revisions/{rev["id"]}/').status_code, 404)

    def test_dated_snapshot_and_mapping_survive_later_configuration(self):
        future = Tank.objects.create(station=self.station, label='T2', product_type='PMS')
        later_mapping = PumpTankMapping.objects.create(pump=self.pump, tank=future, effective_from='2026-02-02', recorded_by=self.owner)
        old = self.operational('2026-02-01')
        new = self.operational('2026-02-02')
        self.assertEqual(next(r for r in old['readings'] if r['nozzle'])['mapping'], self.mapping.id)
        self.assertEqual(next(r for r in new['readings'] if r['nozzle'])['mapping'], later_mapping.id)

    def test_later_legacy_calculation_cannot_skip_stage_history(self):
        from daily_ops.api.views import calculate_submitted_entry
        self.operational('2026-02-01')
        later = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-02-02', status='submitted', submitted_at=timezone.now(), calculation_status='pending')
        with self.assertLogs('daily_ops.api.views', level='ERROR'):
            calculate_submitted_entry(later)
        later.refresh_from_db()
        self.assertEqual(later.calculation_status, 'unavailable')
        self.assertIn('two-stage trading history', later.calculation_reason)
        self.assertFalse(DailyResult.objects.filter(daily_entry=later).exists())

    def test_fact_edit_rolls_back_on_database_failure(self):
        rev = self.create()
        with patch('daily_ops.api.stages.StageDelivery.objects.create', side_effect=RuntimeError('database failure')):
            with self.assertRaises(RuntimeError):
                self.api.patch(f'/api/stage-revisions/{rev["id"]}/', {'expected_version': rev['version'], 'readings':[{'tank':self.tank.id, 'closing':'22'}], 'deliveries':[{'tank':self.tank.id, 'delivery_date':'2026-02-01', 'purchased':'4', 'received':'3'}]}, format='json')
        self.assertFalse(StageReading.objects.filter(revision_id=rev['id']).exists())
        self.assertEqual(StageRevision.objects.get(pk=rev['id']).version, rev['version'])

    def test_no_stage_models_are_writable_via_admin(self):
        from django.contrib import admin
        from daily_ops.models import StageDelivery, StageMovement, StageFinancialFact, TradingDay
        for model in (StageRevision, StageReading, StageEvidence, StageDelivery, StageMovement, StageFinancialFact, TradingDay):
            self.assertNotIn(model, admin.site._registry)

    def test_downstream_failure_does_not_erase_facts_or_evidence(self):
        rev = self.create()
        rev = self.patch(rev, readings=[{'nozzle':self.nozzle.id, 'closing':'100'}, {'tank':self.tank.id, 'closing':'1000'}])
        for reading in rev['readings']:
            self.upload(rev, reading['id'])
        with patch('daily_ops.api.stages.process_submitted_stage', side_effect=RuntimeError('processing failure')), self.assertLogs('daily_ops.api.stages', level='ERROR'):
            submitted = self.submit(rev)
        self.assertEqual(submitted['status'], 'submitted')
        self.assertIn('facts were saved', submitted['calculation_reason'])
        self.assertEqual(StageReading.objects.filter(revision_id=rev['id']).count(), 2)
        self.assertEqual(StageEvidence.objects.filter(revision_id=rev['id']).count(), 2)
        self.api.force_authenticate(self.owner)
        self.assertEqual(self.api.get(f'/api/stage-revisions/{rev["id"]}/').status_code, 200)

    def test_financial_stage_evidence_is_private_and_immutable(self):
        rev = self.create(stage='financial')
        rev = self.patch(rev, financial_facts=[{'classification':'gross_cash_sales','amount':'10'}, {'classification':'actual_remaining_cash','amount':'4'}])
        response = self.api.post(f'/api/stage-revisions/{rev["id"]}/evidence/', {'idempotency_key':str(uuid.uuid4()), 'financial_fact':str(rev['financial_facts'][0]['id']), 'image':SimpleUploadedFile('receipt.pdf', b'%PDF-1.4', content_type='application/pdf')}, format='multipart')
        self.assertEqual(response.status_code, 201, response.data)
        evidence_id = response.data['id']
        self.submit(rev)
        self.api.force_authenticate(self.owner)
        self.assertEqual(self.api.get(f'/api/stage-evidence/{evidence_id}/').status_code, 200)
        self.api.force_authenticate(self.foreign)
        self.assertEqual(self.api.get(f'/api/stage-evidence/{evidence_id}/').status_code, 404)

    def test_owner_can_verify_missing_opening_after_fact_submission(self):
        first = self.operational('2026-02-01')
        self.api.force_authenticate(self.owner)
        response = self.api.post('/api/station/openings/', {'nozzle':self.nozzle.id, 'trading_date':'2026-02-01', 'reading':'0'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        detail = self.api.get(f'/api/stage-revisions/{first["id"]}/').data
        nozzle = next(r for r in detail['readings'] if r['nozzle'])
        self.assertIsNone(nozzle['opening'])
        self.assertFalse(nozzle['opening_is_current'])

    def test_equipment_api_records_snapshot_and_prevents_unsafe_change(self):
        from datetime import datetime, timezone as dt_timezone
        from daily_ops.models import EquipmentSnapshot
        EquipmentSnapshot.objects.all().delete()
        self.api.force_authenticate(self.owner)
        with patch('django.utils.timezone.now', return_value=datetime(2026, 2, 1, 10, tzinfo=dt_timezone.utc)):
            created = self.api.post('/api/station/equipment/tanks/', {'label':'Second tank', 'product_type':'PMS'}, format='json')
            self.assertEqual(created.status_code, 201, created.data)
            snapshot = EquipmentSnapshot.objects.get()
            self.assertEqual(set(snapshot.tank_ids), {self.tank.id, created.data['id']})
            self.api.force_authenticate(self.manager)
            rev = self.create('2026-02-01')
            rev = self.patch(rev, confirmed_none=['deliveries'], readings=[{'nozzle':self.nozzle.id,'closing':'1'}, {'tank':self.tank.id,'closing':'2'}])
            for reading in rev['readings']:
                self.upload(rev, reading['id'])
            self.assertEqual(self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/', {'expected_version':rev['version']}, format='json').status_code, 400)
            rev = self.patch(rev, readings=[{'nozzle':self.nozzle.id,'closing':'1'}, {'tank':self.tank.id,'closing':'2'}, {'tank':created.data['id'],'closing':'0'}])
            added = next(r for r in rev['readings'] if r['tank'] == created.data['id'])
            self.upload(rev, added['id'])
            self.submit(rev)
            self.api.force_authenticate(self.owner)
            self.assertEqual(self.api.patch(f'/api/station/equipment/tanks/{self.tank.id}/', {'active':False}, format='json').status_code, 400)

    def test_multiple_product_attributed_cash_facts_are_preserved(self):
        rev = self.create(stage='financial')
        rev = self.patch(rev, financial_facts=[{'classification':'gross_cash_sales','amount':'100','product_type':'PMS'}, {'classification':'gross_cash_sales','amount':'50','product_type':'AGO'}, {'classification':'actual_remaining_cash','amount':'120'}])
        submitted = self.submit(rev)
        self.assertEqual([(f['product_type'], f['amount']) for f in submitted['financial_facts'][:2]], [('PMS', '100.00'), ('AGO', '50.00')])

    def test_draft_evidence_can_be_explicitly_removed_but_submitted_cannot(self):
        rev = self.create()
        rev = self.patch(rev, readings=[{'nozzle':self.nozzle.pk, 'closing':'1'}, {'tank':self.tank.pk, 'closing':'2'}])
        first = self.upload(rev, rev['readings'][0]['id'])
        self.assertEqual(self.api.delete(f'/api/stage-evidence/{first["id"]}/').status_code, 204)
        self.assertFalse(StageEvidence.objects.filter(pk=first['id']).exists())
        for reading in rev['readings']:
            self.upload(rev, reading['id'])
        submitted = self.submit(rev)
        evidence = submitted['evidence'][0]['id']
        self.assertEqual(self.api.delete(f'/api/stage-evidence/{evidence}/').status_code, 404)
        self.assertTrue(StageEvidence.objects.filter(pk=evidence).exists())

    def test_fact_with_evidence_can_be_edited_in_place_without_losing_attachment(self):
        rev = self.create(stage='financial')
        facts = [{'classification':'gross_cash_sales','amount':'10'}, {'classification':'actual_remaining_cash','amount':'5'}]
        rev = self.patch(rev, financial_facts=facts)
        fact_id = rev['financial_facts'][0]['id']
        evidence = self.api.post(f'/api/stage-revisions/{rev["id"]}/evidence/', {'idempotency_key':str(uuid.uuid4()), 'financial_fact':str(fact_id), 'image':SimpleUploadedFile('receipt.pdf', b'%PDF-1.4', content_type='application/pdf')}, format='multipart')
        self.assertEqual(evidence.status_code, 201, evidence.data)
        facts[0]['id'], facts[0]['amount'] = fact_id, '12'
        facts[1]['id'] = rev['financial_facts'][1]['id']
        rev = self.patch(rev, financial_facts=facts)
        self.assertEqual(rev['financial_facts'][0]['amount'], '12.00')
        self.assertEqual(rev['evidence'][0]['financial_fact_id'], fact_id)
        self.assertEqual(self.submit(rev)['status'], 'submitted')

    def test_correction_leaves_other_station_calculations_untouched(self):
        first = self.operational('2026-02-01')
        foreign_user = User.objects.create_user(username='other-manager', station=self.other, role='manager')
        foreign_entry = DailyEntry.objects.create(station=self.other, manager=foreign_user, entry_date='2026-02-02', status='submitted', submitted_at=timezone.now(), calculation_status='available')
        result = DailyResult.objects.create(daily_entry=foreign_entry, pump_volume='50')
        correction = self.create('2026-02-01', reason='correct', expected_official_revision=first['id'])
        correction = self.patch(correction, readings=[{'nozzle':self.nozzle.id,'closing':'105'}, {'tank':self.tank.id,'closing':'1000'}])
        for reading in correction['readings']:
            self.upload(correction, reading['id'])
        self.submit(correction)
        foreign_entry.refresh_from_db()
        self.assertEqual(foreign_entry.calculation_status, 'available')
        self.assertEqual(DailyResult.objects.get(pk=result.id).pump_volume, Decimal('50'))

    def test_financial_stage_does_not_hide_legacy_operational_closing(self):
        from daily_ops.models import TankReading
        legacy = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-01-31', status='submitted', submitted_at=timezone.now(), calculation_status='unavailable')
        source = TankReading.objects.create(daily_entry=legacy, tank=self.tank, closing_reading='70')
        financial = self.create('2026-01-31', 'financial', reason='Correct historical financial facts', legacy_entry=legacy.id)
        financial = self.patch(financial, financial_facts=[{'classification':'gross_cash_sales','amount':'10'}, {'classification':'actual_remaining_cash','amount':'10'}])
        self.submit(financial)
        operational = self.operational('2026-02-01', tank='65')
        reading = next(r for r in operational['readings'] if r['tank'])
        self.assertEqual(reading['legacy_tank_reading'], source.id)
        self.assertEqual(reading['opening'], '70.00')

    def test_missing_stored_photo_prevents_submission_without_erasing_draft(self):
        rev = self.create()
        rev = self.patch(rev, confirmed_none=['deliveries'], readings=[{'nozzle':self.nozzle.pk,'closing':'1'}, {'tank':self.tank.pk,'closing':'2'}])
        for reading in rev['readings']:
            self.upload(rev, reading['id'])
        with patch('django.core.files.storage.filesystem.FileSystemStorage.exists', return_value=False):
            response = self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/', {'expected_version':rev['version']}, format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(StageRevision.objects.get(pk=rev['id']).status, 'draft')
        self.assertEqual(StageEvidence.objects.filter(revision_id=rev['id']).count(), 2)

    def test_equipment_absent_from_dated_snapshot_cannot_be_submitted(self):
        future = Tank.objects.create(station=self.station, label='Future tank', product_type='PMS')
        rev = self.create()
        rev = self.patch(rev, readings=[{'nozzle':self.nozzle.id, 'closing':'1'}, {'tank':self.tank.id, 'closing':'2'}, {'tank':future.id, 'closing':'3'}], confirmed_none=['deliveries'])
        for reading in rev['readings']:
            self.upload(rev, reading['id'])
        response = self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/', {'expected_version':rev['version']}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(StageReading.objects.filter(revision_id=rev['id']).count(), 3)

    def test_legacy_writes_are_disabled_but_records_remain_readable(self):
        entry = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-01-31', status='submitted', submitted_at=timezone.now(), calculation_status='unavailable')
        self.assertEqual(self.api.get(f'/api/daily-entries/{entry.id}/').status_code, 200)
        for response in (self.api.post('/api/daily-entries/', {}, format='json'), self.api.patch(f'/api/daily-entries/{entry.id}/', {}, format='json'), self.api.delete(f'/api/daily-entries/{entry.id}/'), self.api.post(f'/api/daily-entries/{entry.id}/finalise/', {}, format='json')):
            self.assertEqual(response.status_code, 410)
            self.assertIn('two-stage', response.data['detail'])
        self.assertTrue(DailyEntry.objects.filter(pk=entry.pk).exists())

    def test_legacy_transition_requires_lineage_reason_and_keeps_other_stage(self):
        legacy = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-02-01', status='submitted', submitted_at=timezone.now(), calculation_status='unavailable')
        response = self.api.post('/api/trading-days/2026-02-01/financial/draft/', {}, format='json')
        self.assertEqual(response.status_code, 400)
        draft = self.create('2026-02-01', 'financial', legacy_entry=legacy.pk, reason='Correct historical financial data')
        self.assertEqual(draft['legacy_entry'], legacy.pk)
        draft = self.patch(draft, financial_facts=[{'classification':'gross_cash_sales', 'amount':'10'}, {'classification':'actual_remaining_cash','amount':'8'}])
        self.submit(draft)
        self.assertTrue(DailyEntry.objects.filter(pk=legacy.pk).exists())
        self.assertEqual(self.api.get(f'/api/daily-entries/{legacy.id}/').status_code, 200)
        day = self.api.get('/api/trading-days/2026-02-01/').data
        self.assertEqual(day['stages']['operational']['legacy_source'], legacy.id)
        self.assertIsNone(day['stages']['financial']['legacy_source'])
        self.api.force_authenticate(self.owner)
        report = self.api.get('/api/reports/daily-results/', {'date':'2026-02-01'}).data
        self.api.force_authenticate(self.manager)
        self.assertEqual(report['completeness']['submitted_trading_days'], 1)
        self.assertFalse(report['completeness']['totals_complete'])

    def test_owner_handover_preserves_facts_evidence_and_rejects_stale_writes(self):
        rev = self.create()
        rev = self.patch(rev, readings=[{'nozzle':self.nozzle.id,'closing':'15'}])
        evidence = self.upload(rev, rev['readings'][0]['id'])
        new = User.objects.create_user(username='new_manager', station=self.station, role='manager')
        payload = {'manager':new.id, 'expected_version':rev['version'], 'reason':'Manager unavailable', 'idempotency_key':str(uuid.uuid4())}
        self.assertEqual(self.api.post(f'/api/stage-revisions/{rev["id"]}/handover/', payload, format='json').status_code, 404)
        self.api.force_authenticate(self.foreign)
        self.assertEqual(self.api.post(f'/api/stage-revisions/{rev["id"]}/handover/', payload, format='json').status_code, 404)
        self.api.force_authenticate(self.owner)
        response = self.api.post(f'/api/stage-revisions/{rev["id"]}/handover/', payload, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['draft_owner'], new.id)
        self.assertEqual(response.data['handovers'][0]['reason'], 'Manager unavailable')
        self.assertEqual(response.data['evidence'][0]['id'], evidence['id'])
        self.assertEqual(self.api.post(f'/api/stage-revisions/{rev["id"]}/handover/', payload, format='json').status_code, 200)
        self.api.force_authenticate(self.manager)
        self.assertEqual(self.api.patch(f'/api/stage-revisions/{rev["id"]}/', {'expected_version':rev['version'], 'notes':'stale'}, format='json').status_code, 400)
        self.api.force_authenticate(new)
        self.assertEqual(self.api.patch(f'/api/stage-revisions/{rev["id"]}/', {'expected_version':rev['version'], 'notes':'stale'}, format='json').status_code, 400)
        updated = self.api.patch(f'/api/stage-revisions/{rev["id"]}/', {'expected_version':response.data['version'], 'notes':'continued'}, format='json')
        self.assertEqual(updated.status_code, 200)

    def test_handover_rolls_back_ownership_and_audit_on_database_failure(self):
        from daily_ops.models import DraftHandover
        rev = self.create()
        new = User.objects.create_user(username='next_manager', station=self.station, role='manager')
        self.api.force_authenticate(self.owner)
        payload = {'manager':new.id, 'expected_version':rev['version'], 'reason':'Cover shift', 'idempotency_key':str(uuid.uuid4())}
        with patch('daily_ops.api.stages.StageRevision.save', side_effect=RuntimeError('database failure')):
            with self.assertRaises(RuntimeError):
                self.api.post(f'/api/stage-revisions/{rev["id"]}/handover/', payload, format='json')
        self.assertFalse(DraftHandover.objects.exists())
        self.assertEqual(StageRevision.objects.get(pk=rev['id']).draft_owner_id, self.manager.id)

    def test_foreign_nozzle_cannot_be_added_to_station_draft(self):
        pump = Pump.objects.create(station=self.other, label='Foreign pump', product_type='PMS')
        nozzle = Nozzle.objects.create(pump=pump, label='Foreign nozzle')
        rev = self.create()
        response = self.api.patch(f'/api/stage-revisions/{rev["id"]}/', {'expected_version':rev['version'], 'readings':[{'nozzle':nozzle.id, 'closing':'10'}]}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(StageReading.objects.filter(revision_id=rev['id']).exists())

    def test_historical_attestation_is_owner_only_station_scoped_and_versioned(self):
        url = '/api/trading-days/2026-02-01/equipment-resolution/'
        payload = {'nozzle_ids':[self.nozzle.id], 'tank_ids':[self.tank.id], 'reason':'Verified dated records'}
        self.assertEqual(self.api.post(url, payload, format='json').status_code, 404)
        self.api.force_authenticate(self.foreign)
        self.assertEqual(self.api.post(url, payload, format='json').status_code, 400)
        self.api.force_authenticate(self.owner)
        result = self.api.post(url, payload, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(self.api.post(url, payload, format='json').status_code, 400)
        payload['expected_revision'] = result.data['id']
        payload['reason'] = 'Corrected documented configuration'
        corrected = self.api.post(url, payload, format='json')
        self.assertEqual(corrected.status_code, 201, corrected.data)
        self.assertEqual(corrected.data['supersedes'], result.data['id'])
        self.assertEqual(len(self.api.get(url).data), 2)

    def test_preexisting_stage_with_unlinked_legacy_can_be_corrected_without_overwrite(self):
        from daily_ops.models import TradingDay
        legacy = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-02-01', status='submitted', submitted_at=timezone.now(), calculation_status='unavailable')
        day = TradingDay.objects.create(station=self.station, trading_date='2026-02-01')
        previous = StageRevision.objects.create(day=day, stage='financial', created_by=self.manager, status='submitted', submitted_by=self.manager, submitted_at=timezone.now(), needs_legacy_review=True)
        self.assertTrue(self.api.get(f'/api/stage-revisions/{previous.id}/').data['legacy_lineage_unresolved'])
        state = self.api.get('/api/trading-days/2026-02-01/').data['stages']['financial']
        self.assertEqual(state['state'], 'incomplete')
        self.assertIsNone(state['official_revision'])
        self.assertEqual(self.api.post('/api/trading-days/2026-02-01/financial/draft/', {'reason':'Restore lineage', 'expected_official_revision':previous.id}, format='json').status_code, 400)
        correction = self.create('2026-02-01', 'financial', reason='Restore lineage', expected_official_revision=previous.id, legacy_entry=legacy.id)
        self.assertEqual(correction['legacy_entry'], legacy.id)
        self.assertEqual(correction['previous_revision'], previous.id)
        previous.refresh_from_db()
        self.assertIsNone(previous.legacy_entry_id)

    def test_unknown_empty_submission_rejected_and_handover_attestation_preserve_photo(self):
        from daily_ops.models import EquipmentSnapshot
        EquipmentSnapshot.objects.all().delete()
        rev = self.create()
        self.assertEqual(self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/', {'expected_version':rev['version']}, format='json').status_code, 400)
        rev = self.patch(rev, confirmed_none=['deliveries'], readings=[{'nozzle':self.nozzle.id, 'closing':'4'}])
        photo = self.upload(rev, rev['readings'][0]['id'])
        new = User.objects.create_user(username='relief', station=self.station, role='manager')
        self.api.force_authenticate(self.owner)
        handover = self.api.post(f'/api/stage-revisions/{rev["id"]}/handover/', {'manager':new.id, 'expected_version':rev['version'], 'reason':'Relief shift', 'idempotency_key':str(uuid.uuid4())}, format='json')
        self.assertEqual(handover.status_code, 200, handover.data)
        resolution = self.api.post('/api/trading-days/2026-02-01/equipment-resolution/', {'nozzle_ids':[self.nozzle.id], 'tank_ids':[], 'reason':'Verified historical register'}, format='json')
        self.assertEqual(resolution.status_code, 201, resolution.data)
        self.api.force_authenticate(new)
        result = self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/', {'expected_version':handover.data['version']}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['evidence'][0]['id'], photo['id'])
        self.assertEqual(result.data['submitted_by'], new.id)
        self.assertEqual(result.data['created_by'], self.manager.id)

    def test_legacy_evidence_upload_and_retry_are_disabled(self):
        from daily_ops.models import PumpReading
        entry = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-01-31', status='draft')
        reading = PumpReading.objects.create(daily_entry=entry, pump=self.pump, closing_reading=10)
        self.assertEqual(self.api.post(f'/api/readings/pumps/{reading.id}/evidence/', {}, format='multipart').status_code, 410)
        self.api.force_authenticate(self.owner)
        self.assertEqual(self.api.post(f'/api/daily-entries/{entry.id}/retry-calculation/', {}, format='json').status_code, 410)

    def test_preexisting_unverified_stage_is_incomplete_and_can_be_corrected(self):
        from daily_ops.models import TradingDay
        day = TradingDay.objects.create(station=self.station, trading_date='2026-02-01')
        previous = StageRevision.objects.create(day=day, stage='operational', created_by=self.manager, status='submitted', submitted_by=self.manager, submitted_at=timezone.now(), needs_equipment_review=True)
        state = self.api.get('/api/trading-days/2026-02-01/').data['stages']['operational']
        self.assertEqual(state['state'], 'incomplete')
        self.assertEqual(state['incomplete_revision'], previous.id)
        self.assertIsNone(state['official_revision'])
        self.assertEqual(self.api.get('/api/trading-days/2026-02-01/operational/official/').status_code, 404)
        self.api.force_authenticate(self.owner)
        report = self.api.get('/api/reports/daily-results/', {'date':'2026-02-01'}).data
        self.api.force_authenticate(self.manager)
        self.assertEqual(report['completeness']['unavailable_calculation_days'], 1)
        self.assertIn('equipment review', report['completeness']['unavailable_calculations'][0]['reason'])
        self.api.force_authenticate(self.owner)
        response = self.api.post('/api/trading-days/2026-02-01/equipment-resolution/', {'nozzle_ids':[self.nozzle.id], 'tank_ids':[self.tank.id], 'reason':'Historical configuration checked'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.api.force_authenticate(self.manager)
        correction = self.create('2026-02-01', reason='Complete previously unverified equipment', expected_official_revision=previous.id)
        correction = self.patch(correction, readings=[{'nozzle':self.nozzle.id,'closing':'4'}, {'tank':self.tank.id,'closing':'9'}])
        for reading in correction['readings']:
            self.upload(correction, reading['id'])
        submitted = self.submit(correction)
        self.assertEqual(submitted['previous_revision'], previous.id)
        self.assertTrue(StageRevision.objects.get(pk=previous.id).needs_equipment_review)
        self.assertEqual(self.api.get('/api/trading-days/2026-02-01/operational/official/').data['id'], submitted['id'])

class LegacyEvidenceCloseTests(TransactionTestCase):
    # Closing a streaming response sends request_finished and closes database
    # connections; exercise that behavior outside TestCase's class transaction.
    setUp = StageAPITests.setUp
    create = StageAPITests.create
    patch = StageAPITests.patch
    submit = StageAPITests.submit

    def test_legacy_evidence_remains_accessible_after_stage_correction(self):
        from daily_ops.models import PumpReading, PumpReadingEvidence
        legacy = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-02-01', status='submitted', submitted_at=timezone.now(), calculation_status='unavailable')
        reading = PumpReading.objects.create(daily_entry=legacy, pump=self.pump, closing_reading='42')
        evidence = PumpReadingEvidence.objects.create(pump_reading=reading, uploaded_by=self.manager, image=SimpleUploadedFile('legacy.png', PNG, content_type='image/png'))
        draft = self.create('2026-02-01', 'financial', legacy_entry=legacy.id, reason='Correct financial facts')
        draft = self.patch(draft, financial_facts=[{'classification':'gross_cash_sales','amount':'2'}, {'classification':'actual_remaining_cash','amount':'1'}])
        self.submit(draft)
        self.api.force_authenticate(self.owner)
        self.assertEqual(self.api.get(f'/api/daily-entries/{legacy.id}/').status_code, 200)
        response = self.api.get(f'/api/evidence/pump/{evidence.id}/image/')
        self.assertEqual(response.status_code, 200)
        response.close()
        self.assertTrue(PumpReadingEvidence.objects.filter(pk=evidence.id).exists())
