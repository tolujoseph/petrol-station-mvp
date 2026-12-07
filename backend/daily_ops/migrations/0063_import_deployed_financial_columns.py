"""Carry over named financial columns from the previously deployed application.

The old tables and migration records remain intact for audit and rollback.
Only classifications with an exact equivalent are imported automatically.
"""
import uuid
from django.db import migrations


def import_columns(apps, schema_editor):
    connection = schema_editor.connection
    if 'daily_ops_transactioncolumn' not in connection.introspection.table_names():
        return
    fields = apps.get_model('daily_ops', 'FinancialFieldVersion')
    users = apps.get_model('daily_ops', 'User')
    mapping = {'POS': 'pos_sales', 'CREDIT': 'credit_sales', 'transfer': 'sales_transfer',
               'expense': 'expense', 'shell_deposit': 'deposit'}
    with connection.cursor() as cursor:
        cursor.execute('SELECT id, station_id, label, transaction_type, active FROM daily_ops_transactioncolumn ORDER BY id')
        rows = cursor.fetchall()
    for pk, station_id, label, kind, active in rows:
        if kind not in mapping:
            raise RuntimeError('A deployed financial column needs an explicit classification before migration.')
        owner = users.objects.using(connection.alias).filter(station_id=station_id, role='owner').order_by('id').first()
        if owner is None:
            raise RuntimeError('A deployed financial column has no existing station owner.')
        fields.objects.using(connection.alias).get_or_create(
            station_id=station_id, key=uuid.uuid5(uuid.NAMESPACE_URL, f'petrol-station/legacy-column/{pk}'),
            defaults={'name': label, 'classification': mapping[kind], 'active': active,
                      'created_by_id': owner.pk,
                      'reason': 'Imported existing station configuration during the owner workflow upgrade; no new owner decision.'})


class Migration(migrations.Migration):
    dependencies = [('daily_ops', '0062_accessadministrationevent')]
    operations = [migrations.RunPython(import_columns, migrations.RunPython.noop)]
