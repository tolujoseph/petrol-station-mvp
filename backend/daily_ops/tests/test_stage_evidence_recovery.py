import hashlib
import uuid
from io import BytesIO
from unittest.mock import patch
from PIL import Image
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from daily_ops.models import StageEvidence, StageReading, EvidenceRecovery, User
from daily_ops.tests import test_stages_api
from daily_ops.api.stages import EvidenceMissing, EvidenceStorageUnavailable
from daily_ops.tests.answers import answer


class EvidenceRecoveryTests(TestCase):
    setUp = test_stages_api.StageAPITests.setUp
    create = test_stages_api.StageAPITests.create
    patch = test_stages_api.StageAPITests.patch
    upload = test_stages_api.StageAPITests.upload
    submit = test_stages_api.StageAPITests.submit

    def file(self, content=None, name='original.png'):
        return SimpleUploadedFile(name, content if content is not None else test_stages_api.PNG, content_type='image/png')

    def other_png(self):
        output = BytesIO(); Image.new('RGB', (1, 1), 'blue').save(output, format='PNG')
        return output.getvalue()

    def draft_reading(self):
        rev = self.create()
        rev = self.patch(rev, readings=[{'nozzle': self.nozzle.id, 'closing':'1'}])
        key = uuid.uuid4(); reading = rev['readings'][0]['id']
        result = self.api.post(f'/api/stage-revisions/{rev["id"]}/evidence/', {'reading':str(reading), 'reading_revision':str(StageReading.objects.get(pk=reading).closing_revision), 'idempotency_key':str(key), 'image':self.file()}, format='multipart')
        self.assertEqual(result.status_code, 201)
        return rev, reading, key, StageEvidence.objects.get(pk=result.data['id'])

    def replay(self, revision, reading, key, content=None):
        return self.api.post(f'/api/stage-revisions/{revision}/evidence/', {'reading':str(reading), 'reading_revision':str(StageReading.objects.get(pk=reading).closing_revision), 'idempotency_key':str(key), 'image':self.file(content)}, format='multipart')

    def recover(self, evidence, content=None):
        return self.api.post(f'/api/stage-evidence/{evidence.pk}/recover/', {'image':self.file(content)}, format='multipart')

    def test_missing_retry_matching_recovery_and_repeated_retries(self):
        rev, reading, key, evidence = self.draft_reading()
        name, digest, uploaded, attached = evidence.file.name, evidence.sha256, evidence.uploaded_by_id, evidence.reading_id
        evidence.file.storage.delete(name)
        self.assertEqual(self.replay(rev['id'], reading, key).status_code, 409)
        self.assertEqual(self.api.get(f'/api/stage-evidence/{evidence.id}/').status_code, 409)
        self.assertEqual(self.recover(evidence, self.other_png()).status_code, 409)
        self.assertFalse(evidence.file.storage.exists(name))
        response = self.recover(evidence)
        self.assertEqual(response.status_code, 200); self.assertTrue(response.data['recovered'])
        evidence.refresh_from_db()
        self.assertEqual((evidence.file.name, evidence.sha256, evidence.uploaded_by_id, evidence.reading_id), (name, digest, uploaded, attached))
        self.assertFalse(evidence.file.storage.exists(name))
        self.assertTrue(evidence.file.storage.exists(evidence.recoveries.get(action='restored').storage_name))
        self.assertEqual(self.replay(rev['id'], reading, key).data, {'id': evidence.id, 'replayed': True})
        repeated = self.recover(evidence)
        self.assertEqual(repeated.status_code, 200); self.assertFalse(repeated.data['recovered'])
        self.assertEqual(list(evidence.recoveries.values_list('action', flat=True)), ['restored', 'verified_existing'])
        self.assertEqual(self.api.get(f'/api/stage-evidence/{evidence.id}/recover/').status_code, 200)
        self.assertEqual(self.api.delete(f'/api/stage-evidence/{evidence.id}/').status_code, 409)
        response = self.api.get(f'/api/stage-evidence/{evidence.id}/')
        self.assertEqual(hashlib.sha256(b''.join(response.streaming_content)).hexdigest(), digest)

    def test_storage_service_errors_are_not_misreported_as_missing(self):
        rev, reading, key, evidence = self.draft_reading()
        with patch('django.core.files.storage.filesystem.FileSystemStorage.exists', side_effect=OSError('service timeout')):
            self.assertEqual(self.replay(rev['id'], reading, key).status_code, 503)
            self.assertEqual(self.recover(evidence).status_code, 503)
        with patch('django.core.files.storage.filesystem.FileSystemStorage.open', side_effect=OSError('service timeout')):
            self.assertEqual(self.replay(rev['id'], reading, key).status_code, 503)
            self.assertEqual(self.api.get(f'/api/stage-evidence/{evidence.id}/').status_code, 503)
        self.assertEqual(evidence.recoveries.count(), 0)
        evidence.file.storage.delete(evidence.file.name)
        with patch('django.core.files.storage.filesystem.FileSystemStorage._save', side_effect=OSError('write failed')):
            self.assertEqual(self.recover(evidence).status_code, 503)
        self.assertFalse(evidence.file.storage.exists(evidence.file.name))
        self.assertTrue(StageEvidence.objects.filter(pk=evidence.pk).exists())

    def test_written_file_must_be_verified_before_success(self):
        rev, reading, key, evidence = self.draft_reading()
        evidence.file.storage.delete(evidence.file.name)
        with patch('daily_ops.api.stages.verify_evidence_file', side_effect=[False, EvidenceStorageUnavailable()]):
            self.assertEqual(self.recover(evidence).status_code, 503)
        self.assertEqual(evidence.recoveries.count(), 0)
        retry = self.recover(evidence)
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry.data['recovered'])
        self.assertEqual(evidence.recoveries.get().action, 'restored')

    def test_existing_corrupted_content_is_not_overwritten(self):
        rev, reading, key, evidence = self.draft_reading()
        with evidence.file.storage.open(evidence.file.name, 'wb') as stream: stream.write(self.other_png())
        self.assertEqual(self.replay(rev['id'], reading, key).status_code, 409)
        self.assertEqual(self.api.get(f'/api/stage-evidence/{evidence.id}/').status_code, 409)
        self.assertEqual(self.recover(evidence).status_code, 200)
        with evidence.file.storage.open(evidence.file.name, 'rb') as stream:
            self.assertEqual(stream.read(), self.other_png())
        self.assertEqual(evidence.recoveries.filter(action='restored').count(), 1)
        self.assertEqual(self.replay(rev['id'], reading, key).status_code, 200)
        response = self.api.get(f'/api/stage-evidence/{evidence.id}/')
        self.assertEqual(b''.join(response.streaming_content), test_stages_api.PNG)

    def test_recovered_photo_is_accepted_for_submission_and_can_be_restored_again(self):
        rev = self.create()
        rev = self.patch(rev, readings=[{'nozzle':self.nozzle.id, 'closing':'1'}, {'tank':self.tank.id, 'closing':'2'}])
        photos = [self.upload(rev, row['id']) for row in rev['readings']]
        evidence = StageEvidence.objects.get(pk=photos[0]['id'])
        evidence.file.storage.delete(evidence.file.name)
        recovered = self.recover(evidence); self.assertTrue(recovered.data['recovered'])
        restored = evidence.recoveries.get(action='restored')
        evidence.file.storage.delete(restored.storage_name)
        rev = answer(self.api, rev)
        self.assertEqual(self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/', {'expected_version':rev['version']}, format='json').status_code, 409)
        second = self.recover(evidence); self.assertTrue(second.data['recovered'])
        self.assertEqual(evidence.recoveries.filter(action='restored').count(), 2)
        submitted = self.submit(rev)
        self.assertEqual(submitted['status'], 'submitted')
        self.assertEqual(self.api.get(f'/api/stage-evidence/{evidence.pk}/').status_code, 200)

    def test_missing_earlier_photograph_does_not_block_a_valid_retake(self):
        for day, replacement_value in [('2026-02-01', '100'), ('2026-02-02', '200')]:
            with self.subTest(replacement_value=replacement_value):
                rev = self.create(day=day)
                facts = [{'nozzle': self.nozzle.id, 'closing': '100'}, {'tank': self.tank.id, 'closing': '20'}]
                rev = self.patch(rev, readings=facts)
                nozzle = next(row for row in rev['readings'] if row['nozzle'])
                tank = next(row for row in rev['readings'] if row['tank'])
                original = StageEvidence.objects.get(pk=self.upload(rev, nozzle['id'])['id'])
                self.upload(rev, tank['id'])
                original_binding = original.reading_revision, original.reading_closing, original.file.name, original.sha256
                original.file.storage.delete(original.file.name)

                facts[0]['closing'] = replacement_value
                rev = answer(self.api, self.patch(rev, readings=facts))
                submit_path = f'/api/stage-revisions/{rev["id"]}/submit/'
                body = {'expected_version': rev['version']}
                self.assertIn(self.api.post(submit_path, body, format='json').status_code, (400, 409))
                retake = StageEvidence.objects.get(pk=self.upload(rev, nozzle['id'])['id'])
                retake.file.storage.delete(retake.file.name)
                self.assertEqual(self.api.post(submit_path, body, format='json').status_code, 409)
                with retake.file.storage.open(retake.file.name, 'wb') as stream:
                    stream.write(b'not the original bytes')
                self.assertEqual(self.api.post(submit_path, body, format='json').status_code, 409)
                self.assertEqual(original.recoveries.count(), 0)
                self.assertEqual(self.recover(retake).status_code, 200)
                official = self.submit(rev)

                original.refresh_from_db()
                self.assertEqual((original.reading_revision, original.reading_closing, original.file.name, original.sha256), original_binding)
                nozzle = next(row for row in official['readings'] if row['nozzle'])
                self.assertEqual(nozzle['current_evidence'], [retake.id])
                self.assertCountEqual(nozzle['evidence'], [original.id, retake.id])
                old_photo = next(item for item in official['evidence'] if item['id'] == original.id)
                self.assertEqual(old_photo['storage_issue_at_submission'], 'historical_missing')
                self.assertEqual(original.recoveries.get().action, 'historical_missing')
                self.assertEqual(self.api.get(f'/api/stage-evidence/{original.id}/').status_code, 409)

                correction = self.create(day=day, reason='Review recorded closing', expected_official_revision=rev['id'])
                self.assertEqual(correction['evidence'], [])
                history = self.api.get(f'/api/trading-days/{day}/operational/history/').data
                prior = next(row for row in history if row['id'] == official['id'])
                self.assertEqual(prior['evidence'], official['evidence'])

    def test_database_failure_cleans_unrecorded_recovery_file(self):
        from pathlib import Path
        rev, reading, key, evidence = self.draft_reading()
        evidence.file.storage.delete(evidence.file.name)
        with patch('daily_ops.api.stages.EvidenceRecovery.objects.create', side_effect=RuntimeError('database failure')):
            with self.assertRaises(RuntimeError): self.recover(evidence)
        self.assertFalse(evidence.recoveries.exists())
        self.assertFalse(any(path.is_file() for path in Path(self.media.name).rglob('*')))
        self.assertTrue(StageEvidence.objects.filter(pk=evidence.pk).exists())
        self.assertTrue(self.recover(evidence).data['recovered'])

    def test_delivery_and_financial_evidence_have_same_integrity_rules(self):
        for stage, fact, payload, content in [
            ('operational', 'delivery', {'deliveries':[{'tank':self.tank.id, 'delivery_date':'2026-02-01', 'purchased':'10', 'received':'10'}]}, b'%PDF-1.4 delivery'),
            ('financial', 'financial_fact', {'financial_facts':[{'classification':'expense', 'amount':'5'}]}, b'%PDF-1.4 expense')]:
            with self.subTest(stage=stage):
                rev = self.create('2026-02-01', stage)
                rev = self.patch(rev, **payload)
                fact_id = rev['deliveries' if fact == 'delivery' else 'financial_facts'][0]['id']
                key = uuid.uuid4(); url = f'/api/stage-revisions/{rev["id"]}/evidence/'
                def send(data=content):
                    return self.api.post(url, {fact:str(fact_id), 'idempotency_key':str(key), 'image':SimpleUploadedFile('record.pdf', data, content_type='application/pdf')}, format='multipart')
                first = send(); self.assertEqual(first.status_code, 201)
                evidence = StageEvidence.objects.get(pk=first.data['id']); original_name = evidence.file.name
                evidence.file.storage.delete(original_name)
                self.assertEqual(send().status_code, 409)
                self.assertEqual(self.api.post(f'/api/stage-evidence/{evidence.pk}/recover/', {'image':SimpleUploadedFile('record.pdf', b'wrong', content_type='application/pdf')}, format='multipart').status_code, 409)
                restored = self.api.post(f'/api/stage-evidence/{evidence.pk}/recover/', {'image':SimpleUploadedFile('record.pdf', content, content_type='application/pdf')}, format='multipart')
                self.assertEqual(restored.status_code, 200); self.assertTrue(restored.data['recovered'])
                self.assertEqual(send().status_code, 200)
                evidence.refresh_from_db(); self.assertEqual(evidence.file.name, original_name)
                self.assertEqual(getattr(evidence, fact + '_id'), fact_id)

    def test_submitted_recovery_owner_only_preserves_revision_and_facts(self):
        rev = self.create()
        rev = self.patch(rev, readings=[{'nozzle':self.nozzle.id, 'closing':'1'}, {'tank':self.tank.id, 'closing':'2'}])
        for row in rev['readings']: self.upload(rev, row['id'])
        submitted = self.submit(rev)
        evidence = StageEvidence.objects.filter(revision_id=submitted['id']).first()
        original = (evidence.pk, evidence.file.name, evidence.sha256, evidence.uploaded_by_id, evidence.reading_id, evidence.uploaded_at)
        evidence.file.storage.delete(evidence.file.name)
        self.assertEqual(self.recover(evidence).status_code, 404)
        self.api.force_authenticate(self.foreign)
        self.assertEqual(self.recover(evidence).status_code, 404)
        self.assertEqual(self.api.get(f'/api/stage-evidence/{evidence.pk}/recover/').status_code, 404)
        self.api.force_authenticate(self.owner)
        result = self.recover(evidence)
        self.assertEqual(result.status_code, 200); self.assertTrue(result.data['recovered'])
        evidence.refresh_from_db()
        self.assertEqual((evidence.pk, evidence.file.name, evidence.sha256, evidence.uploaded_by_id, evidence.reading_id, evidence.uploaded_at), original)
        self.assertEqual(evidence.revision.status, 'submitted')
        self.assertEqual(evidence.revision.readings.count(), 2)
        self.assertEqual(evidence.recoveries.get().actor, self.owner)
        self.assertEqual(self.api.delete(f'/api/stage-evidence/{evidence.pk}/').status_code, 404)

    def test_other_same_station_manager_cannot_restore_draft(self):
        rev, reading, key, evidence = self.draft_reading()
        evidence.file.storage.delete(evidence.file.name)
        other = User.objects.create_user(username='unrelated', station=self.station, role='manager')
        self.api.force_authenticate(other)
        self.assertEqual(self.recover(evidence).status_code, 404)
        self.assertFalse(evidence.file.storage.exists(evidence.file.name))
        self.api.force_authenticate(self.owner)
        self.assertEqual(self.recover(evidence).status_code, 200)

    def test_corrupt_original_and_recovery_copy_can_be_recovered_again(self):
        rev, reading, key, evidence = self.draft_reading()
        with evidence.file.storage.open(evidence.file.name, 'wb') as stream:
            stream.write(b'corrupt original')
        self.assertEqual(self.replay(rev['id'], reading, key).status_code, 409)
        self.assertEqual(self.recover(evidence, self.other_png()).status_code, 409)
        self.assertTrue(self.recover(evidence).data['recovered'])
        first = evidence.recoveries.get(action='restored')
        with evidence.file.storage.open(first.storage_name, 'wb') as stream:
            stream.write(b'corrupt recovery')
        self.assertEqual(self.api.get(f'/api/stage-evidence/{evidence.pk}/').status_code, 409)
        self.assertTrue(self.recover(evidence).data['recovered'])
        self.assertEqual(evidence.recoveries.filter(action='restored').count(), 2)
        self.assertEqual(self.replay(rev['id'], reading, key).status_code, 200)
        with evidence.file.storage.open(evidence.file.name, 'rb') as stream:
            self.assertEqual(stream.read(), b'corrupt original')
        with evidence.file.storage.open(first.storage_name, 'rb') as stream:
            self.assertEqual(stream.read(), b'corrupt recovery')

    def test_all_attached_evidence_is_verified_at_submission(self):
        for stage, fact, facts in [
            ('operational', 'delivery', {'deliveries': [{'tank': self.tank.id, 'delivery_date':'2026-02-01', 'purchased':'3', 'received':'3'}], 'readings': [{'nozzle':self.nozzle.id,'closing':'1'}, {'tank':self.tank.id,'closing':'2'}]}),
            ('financial', 'financial_fact', {'financial_facts': [{'classification':'gross_cash_sales','amount':'3'}, {'classification':'actual_remaining_cash','amount':'1'}]})]:
            with self.subTest(stage=stage):
                rev = answer(self.api, self.patch(self.create(stage=stage), **facts))
                for reading in rev['readings']:
                    self.upload(rev, reading['id'])
                fact_id = rev['deliveries' if fact == 'delivery' else 'financial_facts'][0]['id']
                response = self.api.post(f'/api/stage-revisions/{rev["id"]}/evidence/', {fact:str(fact_id), 'idempotency_key':str(uuid.uuid4()), 'image':self.file(b'receipt', 'receipt.pdf')}, format='multipart')
                self.assertEqual(response.status_code, 201)
                evidence = StageEvidence.objects.get(pk=response.data['id'])
                evidence.file.storage.delete(evidence.file.name)
                url = f'/api/stage-revisions/{rev["id"]}/submit/'
                self.assertEqual(self.api.post(url, {'expected_version':rev['version']}, format='json').status_code, 409)
                self.assertEqual(self.recover(evidence, b'receipt').status_code, 200)
                self.assertEqual(self.api.post(url, {'expected_version':rev['version']}, format='json').status_code, 200)

    def test_unverified_upload_is_not_recorded_and_can_be_retried(self):
        from pathlib import Path
        rev = self.patch(self.create(), readings=[{'nozzle':self.nozzle.id, 'closing':'1'}])
        key = uuid.uuid4()
        with patch('daily_ops.api.stages.verify_evidence_file', return_value=False):
            response = self.replay(rev['id'], rev['readings'][0]['id'], key)
        self.assertEqual(response.status_code, 503)
        self.assertFalse(StageEvidence.objects.exists())
        self.assertFalse(any(path.is_file() for path in Path(self.media.name).rglob('*')))
        self.assertEqual(self.replay(rev['id'], rev['readings'][0]['id'], key).status_code, 201)


class EvidenceRecoveryMigrationTests(TransactionTestCase):
    def tearDown(self):
        executor = MigrationExecutor(connection); executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_additive_migration_preserves_submitted_evidence(self):
        old = [('daily_ops', '0034_tank_legacy_invalid_capacity_and_more')]
        new = [('daily_ops', '0035_evidencerecovery')]
        ex = MigrationExecutor(connection); ex.migrate(old); apps = ex.loader.project_state(old).apps
        station = apps.get_model('daily_ops', 'Station').objects.create(name='Legacy')
        user = apps.get_model('daily_ops', 'User').objects.create(username='legacy-evidence', station_id=station.id)
        day = apps.get_model('daily_ops', 'TradingDay').objects.create(station_id=station.id, trading_date='2026-01-01')
        revision = apps.get_model('daily_ops', 'StageRevision').objects.create(day_id=day.id, stage='financial', status='submitted', created_by_id=user.id, submitted_by_id=user.id, submitted_at=timezone.now())
        fact = apps.get_model('daily_ops', 'StageFinancialFact').objects.create(revision_id=revision.id, classification='expense', amount=25)
        evidence = apps.get_model('daily_ops', 'StageEvidence').objects.create(revision_id=revision.id, financial_fact_id=fact.id, file='old/receipt.pdf', uploaded_by_id=user.id, request_key=uuid.uuid4(), sha256='a'*64)
        ex = MigrationExecutor(connection); ex.migrate(new); apps = ex.loader.project_state(new).apps
        row = apps.get_model('daily_ops', 'StageEvidence').objects.get(pk=evidence.id)
        self.assertEqual(row.file.name, 'old/receipt.pdf'); self.assertEqual(row.financial_fact_id, fact.id)
        self.assertEqual(row.sha256, 'a'*64)
        self.assertEqual(apps.get_model('daily_ops', 'StageFinancialFact').objects.get(pk=fact.id).amount, 25)
        self.assertFalse(apps.get_model('daily_ops', 'EvidenceRecovery').objects.exists())
