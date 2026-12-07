from django.db import migrations


REASON = ('The attached historical result has no matching retained original impact '
          'snapshot and dependencies; its original impact cannot be verified.')


def verify_existing_impacts(apps, schema_editor):
    Resolution = apps.get_model('daily_ops', 'FinancialAmbiguityResolution')
    alias = schema_editor.connection.alias
    rows = Resolution.objects.using(alias).filter(result_calculation__isnull=False).select_related(
        'result_calculation', 'revision__day')
    for row in rows.iterator():
        result = row.result_calculation
        snapshot = row.impact_snapshot
        verified = (isinstance(snapshot, dict) and snapshot.get('version') == 1
                    and snapshot.get('financial_revision') == row.revision_id
                    and isinstance(snapshot.get('payload'), dict)
                    and snapshot['payload'] == result.payload
                    and snapshot['payload'].get('status') == result.status
                    and result.status in ('available', 'partial')
                    and result.station_id == row.station_id
                    and result.trading_date == row.revision.day.trading_date
                    and result.financial_revision_id == row.revision_id
                    and result.operational_revision_id == row.impact_operational_revision_id
                    and result.physical_calculation_id == row.impact_physical_calculation_id)
        if not verified:
            Resolution.objects.using(alias).filter(pk=row.pk).update(
                impact_recovery_status='unavailable', impact_recovery_reason=REASON)


class Migration(migrations.Migration):
    dependencies = [('daily_ops', '0043_financialambiguityresolution_impact_recovery_at_and_more')]
    operations = [migrations.RunPython(verify_existing_impacts, migrations.RunPython.noop)]
