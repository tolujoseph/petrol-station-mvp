from django.core.management.base import BaseCommand, CommandError
from rest_framework.exceptions import ValidationError
from daily_ops.api.business_dates import inclusive_dates, query_date
from daily_ops.models import Station
from daily_ops.services.alerts import refresh_day_for_system


class Command(BaseCommand):
    help = 'Refresh a bounded station/date range, including overdue conditions.'

    def add_arguments(self,parser):
        parser.add_argument('--station',type=int,required=True)
        parser.add_argument('--start',required=True)
        parser.add_argument('--end',required=True)

    def handle(self,*args,**options):
        try:
            start = query_date(options['start'], 'start')
            end = query_date(options['end'], 'end')
        except ValidationError as exc:
            raise CommandError(str(exc.detail)) from None
        if end<start or (end-start).days>30: raise CommandError('Specify at most 31 days.')
        station=Station.objects.filter(pk=options['station']).first()
        if not station: raise CommandError('Station not found.')
        for day in inclusive_dates(start, end):
            refresh_day_for_system(station, day)
        self.stdout.write('Alert refresh completed.')
