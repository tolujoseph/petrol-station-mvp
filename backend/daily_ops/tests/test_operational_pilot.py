from io import StringIO
from uuid import uuid4
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command, CommandError
from django.test import TestCase
from django.utils import timezone

from daily_ops.models import (
    BankDeposit, DailyEntry, DailyResult, NotificationOutbox, NotificationRecipient,
    OperationalAlert, ProductReconciliationSettings, StageRevision, TankReading, TankReadingEvidence, User, VerifiedOpening,
)
from daily_ops.services.alerts import refresh_day
from daily_ops.services.notification_delivery import deliver_one
from daily_ops.tests import test_stages_api
from rest_framework.test import APIClient


class OperationalPilotTests(TestCase):
    setUp = test_stages_api.StageAPITests.setUp
    create = test_stages_api.StageAPITests.create
    patch = test_stages_api.StageAPITests.patch
    upload = test_stages_api.StageAPITests.upload
    submit = test_stages_api.StageAPITests.submit
    operational = test_stages_api.StageAPITests.operational

    def enable(self):
        self.station.operational_cutover = timezone.datetime(2026, 2, 1).date()
        self.station.save(update_fields=['operational_cutover'])

    def openings(self):
        for equipment, reading in [({'nozzle': self.nozzle}, 10), ({'tank': self.tank}, 1000)]:
            VerifiedOpening.objects.create(trading_date='2026-02-01', reading=reading, verified_by=self.owner, **equipment)

    def test_cutover_ignores_legacy_stock_requires_all_openings_and_inherits_official_closing(self):
        legacy = DailyEntry.objects.create(
            station=self.station, manager=self.manager, entry_date='2026-01-31', status='submitted',
            submitted_at=timezone.now(), calculation_status='available',
        )
        TankReading.objects.create(daily_entry=legacy, tank=self.tank, closing_reading=999)
        DailyResult.objects.create(daily_entry=legacy, actual_sales=999000)
        args = dict(station=self.station.id, owner=self.owner.id, date='2026-02-01', stdout=StringIO())
        with self.assertRaisesMessage(CommandError, 'Missing verified'):
            call_command('configure_operational_cutover', **args)
        self.enable()
        rev = self.patch(self.create(), confirmed_none=['deliveries'], readings=[
            {'nozzle': self.nozzle.id, 'closing': '110'}, {'tank': self.tank.id, 'closing': '899'},
        ])
        for row in rev['readings']:
            self.upload(rev, row['id'])
        self.assertEqual(self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/',
                                       {'expected_version': rev['version']}, format='json').status_code, 400)
        self.openings()
        preview = self.api.get('/api/trading-days/2026-02-01/reading-setup/').data
        self.assertIn({'tank': self.tank.pk, 'opening': '1000.00', 'gap': False}, preview['openings'])
        first = self.submit(rev)
        self.assertIsNone(first['legacy_entry'])
        self.assertTrue(first['late'])
        self.assertEqual({row['opening'] for row in first['readings']}, {'10.00', '1000.00'})
        second = self.operational('2026-02-02', nozzle='200', tank='800')
        self.assertEqual({row['opening'] for row in second['readings']}, {'110.00', '899.00'})
        self.assertTrue(all(row['opening_source'] for row in second['readings']))
        self.api.force_authenticate(self.owner)
        report = self.api.get('/api/station/reports/periods/', {'start': '2026-01-31', 'end': '2026-02-01'}).json()
        self.assertEqual(report['start'], '2026-02-01')
        self.assertEqual(report['count'], 1)
        self.assertNotIn('legacy.station.actual_sales', report['results'][0].get('source_coverage', {}))
        self.assertEqual(self.api.get(f'/api/daily-entries/{legacy.pk}/').status_code, 200)

    def test_pre_cutover_history_discovers_legacy_without_exposing_pilot_lineage(self):
        mixed = self.operational('2026-01-31')
        self.enable()
        for day in ('2026-01-30', '2026-01-31', '2026-02-01'):
            entry = DailyEntry.objects.create(
                station=self.station, manager=self.manager, entry_date=day, status='submitted',
                submitted_at=timezone.now(), calculation_status='available',
            )
            if day == '2026-01-30':
                reading = TankReading.objects.create(daily_entry=entry, tank=self.tank, closing_reading=850)
                photo = TankReadingEvidence.objects.create(
                    tank_reading=reading, uploaded_by=self.manager,
                    image=SimpleUploadedFile('legacy.png', test_stages_api.PNG, content_type='image/png'),
                )
                image_path = f'/api/evidence/tank/{photo.pk}/image/'
                photo_response = self.api.get(image_path)
                self.assertEqual(photo_response.status_code, 200)
                self.assertEqual(b''.join(photo_response.streaming_content), test_stages_api.PNG)
            with self.subTest(day=day):
                day_url = f'/api/trading-days/{day}/'
                observed = self.api.get(day_url).data
                self.assertIsNone(observed['legacy_entry'])
                self.assertIsNone(observed['stages']['operational']['legacy_source'])
                if day < '2026-02-01':
                    self.assertEqual(observed['historical_legacy_entry'], entry.pk)
                    self.assertEqual(self.api.post(day_url + 'operational/draft/', {
                        'legacy_entry': entry.pk, 'reason': 'Reference only',
                    }, format='json').status_code, 400)
                else:
                    self.assertIsNone(observed['historical_legacy_entry'])

        history = self.api.get('/api/trading-days/2026-01-31/operational/history/').data
        self.assertEqual([row['id'] for row in history], [mixed['id']])
        self.api.force_authenticate(self.owner)
        self.assertIsNotNone(self.api.get('/api/trading-days/2026-01-30/').data['historical_legacy_entry'])
        other_manager = User.objects.create_user(username='other-pilot-manager', station=self.station, role='manager')
        self.api.force_authenticate(other_manager)
        self.assertIsNone(self.api.get('/api/trading-days/2026-01-30/').data['historical_legacy_entry'])
        self.assertEqual(self.api.get(image_path).status_code, 404)
        self.api.force_authenticate(self.foreign)
        self.assertEqual(self.api.get('/api/trading-days/2026-01-30/', HTTP_X_STATION_ID=str(self.station.pk)).status_code, 404)
        self.assertEqual(self.api.get(image_path).status_code, 404)

    def test_cutover_command_preview_apply_and_retry(self):
        self.openings()
        args = dict(station=self.station.pk, owner=self.owner.pk, date='2026-02-01', stdout=StringIO())
        call_command('configure_operational_cutover', **args)
        self.station.refresh_from_db()
        self.assertIsNone(self.station.operational_cutover)
        for _ in range(2):
            call_command('configure_operational_cutover', **args, apply=True)
        self.station.refresh_from_db()
        self.assertEqual(self.station.operational_cutover.isoformat(), '2026-02-01')

    def test_manager_corrections_are_review_only_until_authorized_publication(self):
        self.enable()
        rev = self.patch(self.create(stage='financial'), financial_facts=[
            {'classification': 'gross_cash_sales', 'amount': '100'},
            {'classification': 'actual_remaining_cash', 'amount': '100'},
        ])
        official = self.submit(rev)
        correction = self.create(stage='financial', reason='Correct count', expected_official_revision=rev['id'])
        proposal = self.submit(correction)
        self.assertEqual(proposal['status'], 'proposed')
        url = f'/api/stage-revisions/{proposal["id"]}/publish-proposal/'
        official_url = '/api/trading-days/2026-02-01/financial/official/'
        self.assertEqual(self.api.get(official_url).data['id'], official['id'])
        body = {'expected_version': proposal['version']}
        for actor in [self.manager, self.foreign]:
            self.api.force_authenticate(actor)
            self.assertEqual(self.api.post(url, body, format='json').status_code, 404)
        admin = User.objects.create_user(username='pilot-admin', station=self.station, role='manager',
                                         is_staff=True, is_superuser=True)
        self.api.force_authenticate(admin)
        published = self.api.post(url, body, format='json')
        self.assertEqual(published.status_code, 200, published.data)
        self.assertEqual(published.data['published_by'], admin.pk)
        self.assertEqual(published.data['submitted_by'], self.manager.pk)
        self.assertEqual(self.api.get(official_url).data['id'], proposal['id'])
        self.assertTrue(StageRevision.objects.filter(pk=official['id'], status='submitted').exists())

    def test_deposit_replacement_requires_review_and_out_of_scope_actions_are_disabled(self):
        self.enable()
        endpoint = '/api/station/bank-deposits/'
        original = self.api.post(endpoint, {'idempotency_key': str(uuid4()), 'amount': '100',
                                           'deposit_date': '2026-02-01', 'reference': 'pilot-1'}, format='json')
        self.assertEqual(original.status_code, 201, original.data)
        proposal = self.api.post(endpoint, {'idempotency_key': str(uuid4()), 'amount': '200',
                                    'deposit_date': '2026-02-01', 'reference': 'pilot-1',
                                    'supersedes': original.data['id'], 'reason': 'Count corrected'}, format='json')
        self.assertEqual(proposal.status_code, 201, proposal.data)
        self.assertTrue(proposal.data['awaiting_review'])
        url = f'{endpoint}{proposal.data["id"]}/publish-proposal/'
        self.assertEqual(self.api.post(url, {}, format='json').status_code, 404)
        self.assertEqual(BankDeposit.objects.get(current=True).pk, original.data['id'])
        self.api.force_authenticate(self.owner)
        self.assertEqual(self.api.post(url, {}, format='json').status_code, 200)
        self.assertEqual(BankDeposit.objects.get(current=True).pk, proposal.data['id'])
        self.assertEqual(self.api.get('/api/trading-days/2026-02-01/bank-reconciliation/').status_code, 404)
        self.assertEqual(self.api.post('/api/trading-days/2026-02-01/bank-reconciliation/verify/',
                                       {}, format='json').status_code, 404)
        self.assertEqual(self.api.post('/api/station/accounting-months/2026-02/', {
            'action': 'close', 'allow_incomplete': True, 'reason': 'Pilot', 'idempotency_key': str(uuid4()),
        }, format='json').status_code, 400)

    def test_in_platform_alerts_retained_while_pending_email_is_cancelled(self):
        self.enable()
        recipient = NotificationRecipient.objects.create(station=self.station, email='pilot@example.test', changed_by=self.owner)
        day = self.station.operational_cutover
        prior = OperationalAlert.objects.create(station=self.station, trading_date=day, kind='delivery')
        item = NotificationOutbox.objects.create(alert=prior, recipient=recipient, generation=prior.generation)
        with patch('daily_ops.services.notification_delivery.send_mail') as send:
            self.assertEqual(deliver_one(item.pk), 'cancelled')
            send.assert_not_called()
        refresh_day(self.station, day, self.owner)
        self.assertTrue(OperationalAlert.objects.filter(station=self.station, kind='missing_submission').exists())
        self.assertEqual(NotificationOutbox.objects.count(), 1)

    def test_observed_stock_variance_and_verified_dispenser_test_are_independent(self):
        self.enable()
        self.openings()
        ProductReconciliationSettings.objects.create(station=self.station, product_type='PMS',
                                                     effective_from='2026-02-01', created_by=self.owner)
        self.operational('2026-02-01', nozzle='110', tank='897')
        url = '/api/trading-days/2026-02-01/dispenser-measurements/'
        body = {'nozzle': self.nozzle.id, 'indicated_litres': '20', 'measured_litres': '19.92', 'reference': 'Witnessed test sheet'}
        self.assertEqual(self.api.post(url, body, format='json').status_code, 404)
        self.api.force_authenticate(self.owner)
        calc_url = '/api/trading-days/2026-02-01/physical/'
        result = self.api.post(calc_url).data
        self.assertEqual(result['tank_groups'][0]['raw_difference'], '-3.00')
        self.assertFalse(result['tank_groups'][0]['raw_within_tolerance'])
        observation = self.api.post(url, body, format='json')
        self.assertEqual(observation.status_code, 201, observation.data)
        self.assertEqual(observation.data['measured_minus_indicated_litres'], '-0.080')
        self.assertEqual(self.api.get(calc_url).data['id'], result['id'])
