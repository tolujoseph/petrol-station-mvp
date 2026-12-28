"""Required answers at submission, and what happens to the calculation afterwards."""
from io import StringIO
from unittest.mock import patch as mock
from uuid import uuid4

from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from daily_ops.models import (AccountingMonthEvent, FinancialCalculation, PhysicalCalculation,
                              RecalculationObligation, StageFinancialFact, StageRevision, TradingDay)
from daily_ops.services.alerts import refresh_day
from daily_ops.tests.petrol_station import DAY, PetrolStation

PROCESSING = 'daily_ops.services.processing'


class AnswerTests(PetrolStation, TestCase):
    def draft(self, facts=None, none=()):
        return self.patch(self.create(DAY, 'financial'), financial_facts=facts or self.sales_facts(fuel={}, paid=''), confirmed_none=list(none))

    def test_blank_answers_are_saved_in_a_draft_but_stop_submission_with_each_gap_named(self):
        rev = self.draft()
        rejected = self.send(rev, 400)
        self.assertEqual(rejected['detail'], 'Some answers are missing.')
        ids = {row['classification']: row['id'] for row in rev['financial_facts']}
        self.assertEqual([(row['code'], row['category'], row['fact']) for row in rejected['missing_answers']], [
            ('product', 'gross_cash_sales', ids['gross_cash_sales']), ('product', 'pos_sales', ids['pos_sales']),
            ('product', 'sales_transfer', ids['sales_transfer']), ('payment_method', 'expense', ids['expense']),
            ('category', 'credit_sales', None)])
        self.assertTrue(all(row['message'] for row in rejected['missing_answers']))
        self.assertEqual(StageRevision.objects.get(pk=rev['id']).status, 'draft')
        self.assertEqual(StageFinancialFact.objects.filter(revision_id=rev['id']).count(), 5)
        self.assertFalse(FinancialCalculation.objects.exists())

    def test_deliveries_need_an_answer(self):
        self.openings()
        rev = self.patch(self.create(), readings=[{'tank': self.tank.id, 'closing': '1'}, {'nozzle': self.nozzle.id, 'closing': '1000'},
                                                  {'nozzle': self.second.id, 'closing': '500'}])
        for row in rev['readings']: self.upload(rev, row['id'])
        rejected = self.send(rev, 400)
        self.assertEqual([(row['code'], row['category'], row['fact']) for row in rejected['missing_answers']], [('deliveries', 'deliveries', None)])
        rev = self.patch(rev, confirmed_none=['deliveries'])
        self.assertEqual(self.send(rev)['confirmed_none'], ['deliveries'])

    def test_not_sure_and_none_are_kept_and_carried_into_a_correction(self):
        submitted = self.money(fuel={'product_unknown': True}, paid='unknown')
        self.assertEqual(submitted['confirmed_none'], ['credit_sales'])
        self.assertEqual([row['product_unknown'] for row in submitted['financial_facts']], [True, True, True, False, False])
        correction = self.create(DAY, 'financial', reason='Check', expected_official_revision=submitted['id'])
        self.assertEqual(correction['confirmed_none'], ['credit_sales'])
        self.assertEqual([row['product_unknown'] for row in correction['financial_facts']], [True, True, True, False, False])

    def test_unknown_and_wrong_stage_categories_are_refused(self):
        for stage, key in (('financial', 'deliveries'), ('operational', 'expense'), ('financial', 'gross_cash_sales'), ('financial', 'nonsense')):
            with self.subTest(stage=stage, key=key):
                rev = self.create(DAY, stage)
                refused = self.api.patch(f'/api/stage-revisions/{rev["id"]}/', {'expected_version': rev['version'], 'confirmed_none': [key]}, format='json')
                self.assertEqual(refused.status_code, 400)
                self.assertIn('confirmed_none', refused.data)

    def test_contradictions_are_refused(self):
        rev = self.create(DAY, 'financial')
        url = f'/api/stage-revisions/{rev["id"]}/'
        for body in ({'financial_facts': [{'classification': 'pos_sales', 'amount': '1', 'product_type': 'PMS'}], 'confirmed_none': ['pos_sales']},
                     {'financial_facts': [{'classification': 'pos_sales', 'amount': '1', 'product_type': 'PMS', 'product_unknown': True}]}):
            self.assertEqual(self.api.patch(url, {'expected_version': rev['version'], **body}, format='json').status_code, 400)
        self.assertEqual(self.api.get(url).data['version'], rev['version'])
        with self.assertRaises(IntegrityError), transaction.atomic():
            StageFinancialFact.objects.create(revision_id=rev['id'], classification='pos_sales', amount=1, product_type='PMS', product_unknown=True)
        # A contradiction already in storage is refused at submission as well.
        rev = self.draft(self.sales_facts(), ['credit_sales'])
        StageRevision.objects.filter(pk=rev['id']).update(confirmed_none=['credit_sales', 'pos_sales'])
        self.assertIn('confirmed_none', self.send(rev, 400))

    def test_choosing_a_fuel_replaces_not_sure_and_the_reverse(self):
        rev = self.draft([{'classification': 'gross_cash_sales', 'amount': '1', 'product_unknown': True}])
        row = rev['financial_facts'][0]
        rev = self.patch(rev, financial_facts=[{'id': row['id'], 'amount': '1', 'product_type': 'PMS'}])
        self.assertEqual((rev['financial_facts'][0]['product_type'], rev['financial_facts'][0]['product_unknown']), ('PMS', False))
        rev = self.patch(rev, financial_facts=[{'id': row['id'], 'amount': '1', 'product_unknown': True}])
        self.assertEqual((rev['financial_facts'][0]['product_type'], rev['financial_facts'][0]['product_unknown']), ('', True))

    def test_older_record_without_answers_can_be_answered_in_a_correction(self):
        day = TradingDay.objects.create(station=self.station, trading_date=DAY)
        old = StageRevision.objects.create(day=day, stage='financial', status='submitted', created_by=self.manager, submitted_by=self.manager, submitted_at=timezone.now())
        for kind, amount in (('gross_cash_sales', 100), ('expense', 10), ('actual_remaining_cash', 90)):
            StageFinancialFact.objects.create(revision=old, classification=kind, amount=amount)
        self.as_owner()
        first = self.api.post(f'/api/trading-days/{DAY}/financial-reconciliation/').data
        self.assertEqual([row['code'] for row in first['incomplete']], ['product', 'payment_method', 'category', 'category', 'category'])
        draft = self.create(DAY, 'financial', reason='Answered now', expected_official_revision=old.id)
        self.assertEqual([row['code'] for row in self.send(draft, 400)['missing_answers']],
                         ['product', 'payment_method', 'description', 'category', 'category', 'category'])
        rows = {row['classification']: row for row in draft['financial_facts']}
        draft = self.patch(draft, confirmed_none=['pos_sales', 'sales_transfer', 'credit_sales'], financial_facts=[
            {'id': rows['gross_cash_sales']['id'], 'amount': '100', 'product_type': 'PMS'},
            {'id': rows['expense']['id'], 'amount': '10', 'payment_method': 'cash', 'description': 'Fuse'},
            {'id': rows['actual_remaining_cash']['id'], 'amount': '90'}])
        self.assertTrue(all(row['source_fact_id'] for row in draft['financial_facts']))
        self.send(draft)
        self.assertEqual(self.result()['incomplete'], [])


class ProcessingTests(PetrolStation, TestCase):
    def setUp(self):
        super().setUp()
        self.openings()

    def states(self, day=DAY):
        return dict(RecalculationObligation.objects.filter(station=self.station, trading_date=day).values_list('stage', 'status'))

    def test_repeating_a_submission_repeats_neither_the_record_nor_the_calculation(self):
        rev = self.pumps_and_tank(); money = self.money()
        before = (StageRevision.objects.count(), PhysicalCalculation.objects.count(), FinancialCalculation.objects.count(),
                  list(RecalculationObligation.objects.order_by('id').values_list('attempts', flat=True)))
        for row in (rev, money):
            again = self.send(row)
            self.assertEqual(again['id'], row['id'])
            self.assertEqual(again['processing']['financial']['status'], 'available')
        self.assertEqual(before, (StageRevision.objects.count(), PhysicalCalculation.objects.count(), FinancialCalculation.objects.count(),
                                  list(RecalculationObligation.objects.order_by('id').values_list('attempts', flat=True))))
        self.assertEqual(FinancialCalculation.objects.filter(current=True).count(), 1)
        self.assertEqual(set(StageRevision.objects.values_list('calculation_status', flat=True)), {'unavailable'})

    def test_failed_calculation_keeps_the_record_and_is_visible_and_can_be_retried(self):
        with mock(f'{PROCESSING}.physical_day', side_effect=RuntimeError('broken')), self.assertLogs(PROCESSING, 'ERROR'):
            rev = self.pumps_and_tank()
        self.assertEqual(rev['status'], 'submitted')
        self.assertEqual((rev['processing']['physical']['status'], rev['processing']['financial']['status']), ('failed', 'unavailable'))
        self.assertEqual(StageRevision.objects.get(pk=rev['id']).readings.count(), 3)
        self.assertIn('calculation_pending', self.codes())
        again = self.send(rev)
        self.assertEqual(again['processing']['physical']['status'], 'available')

    def test_failure_inside_the_calculation_is_recorded_as_failed(self):
        with mock('daily_ops.services.physical.calculate', side_effect=RuntimeError('broken')), self.assertLogs(PROCESSING, 'ERROR'):
            self.pumps_and_tank()
        self.assertEqual(self.states()['physical'], 'failed')
        self.assertIn(('calculation_failure', 'physical'), {(a.kind, a.subject) for a in refresh_day(self.station, self.official(stage='operational').day.trading_date, self.owner).filter(active=True)})
        self.assertIn('calculation_failed', self.codes())
        out = StringIO()
        call_command('retry_calculations', station=self.station.id, owner=self.owner.id, stdout=out)
        self.assertIn('0 still pending or failed', out.getvalue())
        self.assertEqual(self.states()['physical'], 'available')
        counts = PhysicalCalculation.objects.count(), FinancialCalculation.objects.count()
        call_command('retry_calculations', station=self.station.id, owner=self.owner.id, stdout=out)
        self.assertEqual((PhysicalCalculation.objects.count(), FinancialCalculation.objects.count()), counts)

    def test_retry_command_reports_a_repeated_failure_and_needs_the_owner(self):
        with mock('daily_ops.services.physical.calculate', side_effect=RuntimeError('broken')), self.assertLogs(PROCESSING, 'ERROR'):
            self.pumps_and_tank()
            with self.assertRaisesMessage(CommandError, DAY):
                call_command('retry_calculations', station=self.station.id, owner=self.owner.id, stdout=StringIO())
        for user in (self.manager, self.foreign):
            with self.assertRaises(CommandError):
                call_command('retry_calculations', station=self.station.id, owner=user.id, stdout=StringIO())

    def test_correcting_an_earlier_day_recalculates_later_days_in_order_up_to_the_limit(self):
        self.pumps_and_tank()
        self.pumps_and_tank('2026-02-02', '24850', '3700', '2700')
        self.pumps_and_tank('2026-02-03', '24750', '3800', '2700')
        before = {row.trading_date.isoformat(): row.id for row in PhysicalCalculation.objects.filter(current=True)}
        self.as_owner()
        draft = self.create(DAY, reason='Misread', expected_official_revision=self.official(stage='operational').id)
        draft = self.patch(draft, readings=[{'tank': self.tank.id, 'closing': '24960'}, {'nozzle': self.nozzle.id, 'closing': '3600'}, {'nozzle': self.second.id, 'closing': '2700'}],
                           deliveries=[{'tank': self.tank.id, 'delivery_date': DAY, 'purchased': '10000', 'received': '9950'}])
        for row in draft['readings']: self.upload(draft, row['id'])
        with mock(f'{PROCESSING}.MAX_FOLLOWING_DAYS', 1):
            sent = self.send(draft)
        following = sent['processing']['following']
        self.assertEqual([str(day) for day in following['calculated']], ['2026-02-02'])
        self.assertEqual([str(day) for day in following['pending']], ['2026-02-03'])
        self.assertEqual(self.states('2026-02-03'), {'physical': 'pending', 'financial': 'pending'})
        self.assertIn('calculation_pending', self.codes('2026-02-03'))
        self.assertNotEqual(PhysicalCalculation.objects.get(trading_date='2026-02-02', current=True).id, before['2026-02-02'])
        self.assertEqual(PhysicalCalculation.objects.get(trading_date='2026-02-02', current=True).payload['tank_groups'][0]['opening'], '24960.00')
        self.assertTrue(PhysicalCalculation.objects.filter(pk=before['2026-02-02'], current=False).exists())

    def test_correcting_an_opening_needs_a_reason_and_recalculates_keeping_the_earlier_result(self):
        self.pumps_and_tank()
        before = PhysicalCalculation.objects.get()
        self.as_owner()
        body = {'tank': self.tank.id, 'trading_date': DAY, 'reading': '20010'}
        self.assertEqual(self.api.post('/api/station/openings/', body, format='json').status_code, 400)
        self.assertEqual(PhysicalCalculation.objects.get().id, before.id)
        saved = self.api.post('/api/station/openings/', {**body, 'reason': 'Dip stick misread'}, format='json')
        self.assertEqual(saved.status_code, 201, saved.data)
        self.assertEqual([str(day) for day in saved.data['recalculation']['calculated']], [DAY])
        self.assertEqual(self.physical()['tank_groups'][0]['tank_movement'], '5010.00')
        before.refresh_from_db()
        self.assertEqual((before.current, before.payload['tank_groups'][0]['tank_movement']), (False, '5000.00'))
        self.as_manager()
        self.assertEqual(self.api.post('/api/station/openings/', {**body, 'reason': 'x'}, format='json').status_code, 404)

    def test_closed_month_is_never_written(self):
        from daily_ops.services.processing import process_day, process_outstanding
        self.pumps_and_tank()
        row = PhysicalCalculation.objects.get()
        RecalculationObligation.objects.update(status='pending')
        AccountingMonthEvent.objects.create(station=self.station, month='2026-02-01', action='close', actor=self.owner, reason='x', request_key=uuid4(), fingerprint='x', conditions={})
        day = self.official(stage='operational').day.trading_date
        self.assertEqual(process_day(self.station, day, self.owner)['physical']['status'], 'blocked_closed_period')
        self.assertEqual(process_outstanding(self.station, self.owner), ([], [day]))
        self.assertEqual(self.states(), {'physical': 'pending', 'financial': 'pending'})
        self.assertEqual(PhysicalCalculation.objects.get().id, row.id)

    def test_a_proposed_correction_changes_nothing_until_it_is_published(self):
        self.pumps_and_tank(); self.money()
        before = self.result()
        draft = self.create(DAY, 'financial', reason='Recount', expected_official_revision=self.official().id)
        draft = self.patch(draft, financial_facts=[{'id': row['id'], 'amount': '1970000' if row['classification'] == 'actual_remaining_cash' else row['amount']} for row in draft['financial_facts']])
        proposed = self.send(draft)
        self.assertEqual(proposed['status'], 'proposed'); self.assertIsNone(proposed['processing'])
        self.assertEqual(self.result()['id'], before['id'])
        self.assertIn('correction_waiting', self.codes())
        self.as_owner()
        published = self.api.post(f'/api/stage-revisions/{draft["id"]}/publish-proposal/', {'expected_version': proposed['version']}, format='json')
        self.assertEqual(published.status_code, 200, published.data)
        self.assertEqual(published.data['processing']['financial']['status'], 'available')
        self.assertEqual(self.result()['cash']['cash_discrepancy'], '0.00')
        self.assertNotIn('cash_shortfall', self.codes())

    def test_calculation_starts_only_after_the_record_is_committed(self):
        seen = []
        def look(revision, actor, **_):
            seen.append(StageRevision.objects.get(pk=revision.pk).status)
            raise RuntimeError('broken')
        with mock('daily_ops.api.stages.process_submitted_stage', side_effect=look), self.assertLogs('daily_ops.api.stages', 'ERROR'):
            money = self.money()
        self.assertEqual(seen, ['submitted'])
        self.assertEqual(money['processing']['financial']['status'], 'failed')
        self.assertTrue(money['calculation_reason'].startswith('Downstream processing failed;'))
        self.assertEqual(self.states()['financial'], 'pending')
        call_command('retry_calculations', station=self.station.id, owner=self.owner.id, stdout=StringIO())
        self.assertFalse(self.official().calculation_reason.startswith('Downstream processing failed;'))


class WordingMigrationTests(TransactionTestCase):
    def tearDown(self):
        executor = MigrationExecutor(connection); executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_status_wording_changes_and_recorded_facts_do_not(self):
        old = [('daily_ops', '0071_independent_dispenser_measurements')]
        executor = MigrationExecutor(connection); executor.migrate(old); apps = executor.loader.project_state(old).apps
        def model(name): return apps.get_model('daily_ops', name)
        station = model('Station').objects.create(name='Old station')
        user = model('User').objects.create(username='old-manager', station_id=station.id)
        day = model('TradingDay').objects.create(station_id=station.id, trading_date=DAY)
        def revision(**fields):
            return model('StageRevision').objects.create(day_id=day.id, stage='financial', status='submitted', created_by_id=user.id,
                                                         submitted_by_id=user.id, submitted_at=timezone.now(), **fields)
        plain = revision()
        invalid = revision(previous_revision_id=plain.id, correction_reason='Fix', calculation_reason='Invalidated by revision 4; recalculation is not yet available.')
        fact = model('StageFinancialFact').objects.create(revision_id=plain.id, classification='pos_sales', amount='12.50')
        self.assertEqual(plain.calculation_reason, 'Two-stage reconciliation is not yet implemented.')
        executor = MigrationExecutor(connection); executor.migrate(executor.loader.graph.leaf_nodes())
        rows = {row.id: row for row in StageRevision.objects.all()}
        self.assertEqual(rows[plain.id].calculation_reason, 'Results are recorded with the physical and financial calculations for this date.')
        self.assertEqual(rows[invalid.id].calculation_reason, 'Invalidated by revision 4; earlier results no longer apply.')
        self.assertEqual((rows[plain.id].confirmed_none, rows[plain.id].status), ([], 'submitted'))
        kept = StageFinancialFact.objects.get(pk=fact.id)
        self.assertEqual((str(kept.amount), kept.product_type, kept.product_unknown), ('12.50', '', False))
