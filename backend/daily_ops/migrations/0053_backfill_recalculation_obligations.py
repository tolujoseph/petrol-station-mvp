from django.db import migrations


def backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    Revision = apps.get_model('daily_ops', 'StageRevision')
    Physical = apps.get_model('daily_ops', 'PhysicalCalculation')
    Financial = apps.get_model('daily_ops', 'FinancialCalculation')
    Obligation = apps.get_model('daily_ops', 'RecalculationObligation')
    days = Revision.objects.using(alias).filter(status='submitted').order_by().values_list('day__station_id', 'day__trading_date').distinct()
    for station_id, day in days.iterator():
        rows = Revision.objects.using(alias).filter(day__station_id=station_id, day__trading_date=day, status='submitted')
        op = rows.filter(stage='operational').order_by('-submitted_at', '-id').first()
        fin = rows.filter(stage='financial').order_by('-submitted_at', '-id').first()
        physical = Physical.objects.using(alias).filter(station_id=station_id, trading_date=day, current=True).first()
        financial = Financial.objects.using(alias).filter(station_id=station_id, trading_date=day, current=True).first()
        if op and (not physical or physical.revision_id != op.id):
            Obligation.objects.using(alias).get_or_create(station_id=station_id, trading_date=day, stage='physical',
                defaults={'status':'pending', 'reason':'No current calculation matches the latest operational submission.'})
        if not financial or financial.operational_revision_id != (op.id if op else None) or financial.financial_revision_id != (fin.id if fin else None) or financial.physical_calculation_id != (physical.id if physical and op and physical.revision_id == op.id else None):
            Obligation.objects.using(alias).get_or_create(station_id=station_id, trading_date=day, stage='financial',
                defaults={'status':'pending', 'reason':'No current calculation matches the latest submitted inputs.'})


class Migration(migrations.Migration):
    dependencies = [('daily_ops', '0052_bankdeposit_voided')]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
