from django.db import migrations
from django.utils import timezone


def invalidate(apps, schema_editor):
    calculations = apps.get_model('daily_ops', 'FinancialCalculation')
    calculations.objects.using(schema_editor.connection.alias).filter(current=True).update(
        current=False, invalidated_at=timezone.now(),
        invalidation_reason='Calculation predates financial coverage and discrepancy safeguards; recalculate.')


class Migration(migrations.Migration):
    dependencies = [('daily_ops', '0036_financialfieldversion_and_more')]
    operations = [migrations.RunPython(invalidate, migrations.RunPython.noop)]
