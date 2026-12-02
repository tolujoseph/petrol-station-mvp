from django.db import migrations
from django.utils import timezone


def invalidate_unsafe_results(apps, schema_editor):
    # Previous versions could mark a null or malformed capacity as known. Keep
    # every payload for audit but require recalculation under the corrected rule.
    Calculation = apps.get_model('daily_ops', 'PhysicalCalculation')
    Calculation.objects.using(schema_editor.connection.alias).filter(current=True).update(
        current=False, invalidated_at=timezone.now(),
        invalidation_reason='Calculation predates strict historical capacity validation; recalculate.')


class Migration(migrations.Migration):
    dependencies = [('daily_ops', '0031_equipmentsnapshot_tank_capacities_and_more')]
    operations = [migrations.RunPython(invalidate_unsafe_results, migrations.RunPython.noop)]
