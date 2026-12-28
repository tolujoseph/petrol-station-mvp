"""Remove "not yet implemented/available" text from calculation metadata.

Only status wording changes. Submitted facts, saved calculations and their
invalidation history are left exactly as recorded.
"""
from django.db import migrations
from django.db.models import F, Value
from django.db.models.functions import Replace

DEFAULT = 'Two-stage reconciliation is not yet implemented.'
KEPT = 'Results are recorded with the physical and financial calculations for this date.'
SUFFIXES = ('; recalculation is not yet available.', '; downstream recalculation is not yet available.')


def reword(apps, schema_editor):
    revisions = apps.get_model('daily_ops', 'StageRevision').objects.all()
    revisions.filter(calculation_reason=DEFAULT).update(calculation_reason=KEPT)
    for rows, field in ((revisions, 'calculation_reason'),
                        (apps.get_model('daily_ops', 'DailyEntry').objects.all(), 'calculation_reason'),
                        (apps.get_model('daily_ops', 'RecalculationObligation').objects.all(), 'reason')):
        for suffix in SUFFIXES:
            rows.filter(**{f'{field}__endswith': suffix}).update(
                **{field: Replace(F(field), Value(suffix), Value('; earlier results no longer apply.'))})


class Migration(migrations.Migration):
    dependencies = [('daily_ops', '0072_submission_answers')]
    operations = [migrations.RunPython(reword, migrations.RunPython.noop)]
