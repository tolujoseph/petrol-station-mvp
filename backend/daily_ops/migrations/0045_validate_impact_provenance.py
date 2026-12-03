from django.db import migrations
from daily_ops.services.financial_impact_provenance_v1 import validate_impact

REASON = ('The attached historical result has no matching retained original impact '
          'snapshot and dependencies; its original impact cannot be verified.')


def validate_existing(apps, schema_editor):
    Resolution = apps.get_model('daily_ops', 'FinancialAmbiguityResolution')
    rows = Resolution.objects.using(schema_editor.connection.alias).exclude(impact_snapshot__isnull=True)
    for row in rows.select_related('revision__day', 'result_calculation', 'impact_operational_revision__day', 'impact_physical_calculation').iterator():
        if not validate_impact(row, row.result_calculation):
            Resolution.objects.using(schema_editor.connection.alias).filter(pk=row.pk).update(
                impact_recovery_status='unavailable', impact_recovery_reason=REASON)


class Migration(migrations.Migration):
    dependencies = [('daily_ops', '0044_verify_resolution_impact_provenance')]
    operations = [migrations.RunPython(validate_existing, migrations.RunPython.noop)]
