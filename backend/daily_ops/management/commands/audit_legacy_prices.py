"""Report legacy prices requiring review without changing historical data."""
from django.core.management.base import BaseCommand
from django.db.models import Q
from daily_ops.models import ProductSettings


class Command(BaseCommand):
    help = 'Identify invalid legacy prices before or after the foundation migration.'

    def handle(self, *args, **options):
        rows = ProductSettings.objects.filter(Q(selling_price__lt=0) | Q(landing_cost__lt=0)).order_by('station_id', 'product_type', 'effective_from')
        for row in rows.iterator():
            self.stdout.write(f'station_id={row.station_id} product={row.product_type} effective_from={row.effective_from} selling_price={row.selling_price} landing_cost={row.landing_cost}')
        self.stdout.write(f'Rows requiring review: {rows.count()}')
