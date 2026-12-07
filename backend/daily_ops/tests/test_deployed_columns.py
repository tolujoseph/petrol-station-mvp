from importlib import import_module
from types import SimpleNamespace
from django.apps import apps
from django.db import connection
from django.test import TransactionTestCase
from daily_ops.models import FinancialFieldVersion, Station, User

import_columns = import_module('daily_ops.migrations.0063_import_deployed_financial_columns').import_columns


class DeployedColumnMigrationTests(TransactionTestCase):
    def test_fresh_database_needs_no_legacy_table(self):
        import_columns(apps, SimpleNamespace(connection=connection))
        self.assertEqual(FinancialFieldVersion.objects.count(), 0)

    def test_existing_columns_keep_labels_classifications_and_hidden_state(self):
        station = Station.objects.create(name='Existing station')
        owner = User.objects.create(username='owner', station=station, role='owner')
        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE daily_ops_transactioncolumn (id integer, station_id integer, label varchar(100), transaction_type varchar(30), active boolean)')
        try:
            with connection.cursor() as cursor:
                cursor.execute('INSERT INTO daily_ops_transactioncolumn VALUES (%s,%s,%s,%s,%s)', [1, station.pk, 'Named POS', 'POS', False])
                cursor.execute('INSERT INTO daily_ops_transactioncolumn VALUES (%s,%s,%s,%s,%s)', [2, station.pk, 'Customer credit', 'CREDIT', True])
            for _ in range(2):
                import_columns(apps, SimpleNamespace(connection=connection))
            self.assertEqual(FinancialFieldVersion.objects.count(), 2)
            pos = FinancialFieldVersion.objects.get(name='Named POS')
            self.assertFalse(pos.active)
            self.assertEqual(pos.classification, 'pos_sales')
            self.assertEqual(pos.created_by_id, owner.pk)
            self.assertEqual(FinancialFieldVersion.objects.get(name='Customer credit').classification, 'credit_sales')
            with connection.cursor() as cursor:
                cursor.execute('SELECT count(*) FROM daily_ops_transactioncolumn')
                self.assertEqual(cursor.fetchone()[0], 2)
        finally:
            with connection.cursor() as cursor:
                cursor.execute('DROP TABLE daily_ops_transactioncolumn')
