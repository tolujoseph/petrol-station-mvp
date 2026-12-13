from datetime import timedelta
from io import StringIO

from django.core.management import call_command, CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from daily_ops.models import FinancialFieldVersion, StageFinancialFact, User
from daily_ops.services.stage_deadlines import LAGOS


class FinancialFieldCutoverTests(TransactionTestCase):
    def test_upgrade_preserves_old_facts_and_publishes_only_active_fields(self):
        executor = MigrationExecutor(connection)
        previous = [('daily_ops', '0067_historical_attempt_optional_context')]
        executor.migrate(previous)
        apps = executor.loader.project_state(previous).apps
        station = apps.get_model('daily_ops', 'Station').objects.create(name='Cutover station')
        users = apps.get_model('daily_ops', 'User')
        owner = users.objects.create(username='cutover-owner', station=station, role='owner')
        manager = users.objects.create(username='cutover-manager', station=station, role='manager')
        fields = apps.get_model('daily_ops', 'FinancialFieldVersion')
        active = {
            kind: fields.objects.create(station=station, created_by=owner, name=name, classification=kind)
            for kind, name in [('pos_sales', 'Main POS'), ('credit_sales', 'Account customer'), ('expense', 'Consumables')]
        }
        inactive = fields.objects.create(station=station, created_by=owner, name='Closed POS',
                                         classification='pos_sales', active=False)
        cutover = timezone.localdate(timezone=LAGOS)
        historic_date = cutover - timedelta(days=1)
        day = apps.get_model('daily_ops', 'TradingDay').objects.create(station=station, trading_date=historic_date)
        revision = apps.get_model('daily_ops', 'StageRevision').objects.create(
            day=day, created_by=manager, status='submitted', stage='financial',
            submitted_by=manager, submitted_at=timezone.now(),
        )
        old_fact = apps.get_model('daily_ops', 'StageFinancialFact').objects.create(
            revision=revision, field_version=active['pos_sales'], classification='pos_sales', amount=20,
        )

        self.migrate_to_latest()
        args = {'station': station.pk, 'owner': owner.pk, 'effective_from': cutover.isoformat(),
                'reason': 'Reviewed opening-day financial configuration'}
        output = StringIO()
        with self.assertRaisesMessage(CommandError, 'authorized station owner'):
            call_command('cutover_financial_fields', **{**args, 'owner': manager.pk}, apply=True, stdout=output)
        with self.assertRaisesMessage(CommandError, 'today or a future trading date'):
            call_command('cutover_financial_fields', **{**args, 'effective_from': historic_date.isoformat()},
                         apply=True, stdout=output)
        call_command('cutover_financial_fields', **args, stdout=output)
        self.assertIn('Would publish 3', output.getvalue())
        self.assertEqual(FinancialFieldVersion.objects.filter(station_id=station.pk).count(), 4)
        call_command('cutover_financial_fields', **args, apply=True, stdout=output)
        call_command('cutover_financial_fields', **args, apply=True, stdout=output)
        self.assertIn('No active undated financial fields require cutover.', output.getvalue())
        self.assertEqual(FinancialFieldVersion.objects.filter(station_id=station.pk).count(), 7)
        self.assertFalse(FinancialFieldVersion.objects.get(pk=inactive.pk).active)
        for original in active.values():
            old = FinancialFieldVersion.objects.get(pk=original.pk)
            self.assertIsNone(old.effective_from)
            self.assertFalse(old.current)
            new = FinancialFieldVersion.objects.get(supersedes=old)
            self.assertEqual((new.effective_from, new.name, new.classification, new.created_by_id, new.reason),
                             (cutover, old.name, old.classification, owner.pk, args['reason']))
        saved = StageFinancialFact.objects.get(pk=old_fact.pk)
        self.assertEqual((saved.field_version_id, saved.classification, saved.amount),
                         (active['pos_sales'].pk, 'pos_sales', 20))

        api = APIClient()
        api.force_authenticate(User.objects.get(pk=manager.pk))
        settings = '/api/station/financial-fields/'
        self.assertEqual(api.get(settings, {'trading_date': historic_date}).data, [])
        applicable = api.get(settings, {'trading_date': cutover}).data
        self.assertCountEqual([item['name'] for item in applicable], [row.name for row in active.values()])
        draft = api.post(f'/api/trading-days/{cutover}/financial/draft/', {}, format='json').data
        written = api.patch(f'/api/stage-revisions/{draft["id"]}/', {
            'expected_version': draft['version'],
            'financial_facts': [{'field_version': item['id'], 'amount': '25'} for item in applicable],
        }, format='json')
        self.assertEqual(written.status_code, 200, written.data)
        self.assertCountEqual([item['classification'] for item in written.data['financial_facts']], active)

    def tearDown(self):
        self.migrate_to_latest()
        super().tearDown()

    @staticmethod
    def migrate_to_latest():
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
