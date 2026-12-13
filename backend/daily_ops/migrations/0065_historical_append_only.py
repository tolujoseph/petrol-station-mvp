from django.db import migrations


TABLES = (
    'daily_ops_historicalimport',
    'daily_ops_historicalworkbook',
    'daily_ops_historicalsourcecell',
    'daily_ops_historicalproductversion',
)


def protect_history(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    schema_editor.execute("""
        CREATE FUNCTION reject_historical_update() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Historical records are append-only';
        END;
        $$
    """)
    for table in TABLES:
        schema_editor.execute(f"""
            CREATE TRIGGER historical_append_only BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION reject_historical_update()
        """)


def remove_protection(apps, schema_editor):
    if schema_editor.connection.vendor != 'postgresql':
        return
    for table in TABLES:
        schema_editor.execute(f'DROP TRIGGER historical_append_only ON {table}')
    schema_editor.execute('DROP FUNCTION reject_historical_update()')


class Migration(migrations.Migration):
    dependencies = [('daily_ops', '0064_historical_import')]
    operations = [migrations.RunPython(protect_history, remove_protection)]
