"""Owner export of submitted source facts, independent of calculations."""
import csv
import json
from django.core.serializers.json import DjangoJSONEncoder
from django.http import StreamingHttpResponse
from django.http import Http404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..services.stages import official_revisions
from .foundation import query_date, station_for
from .stages import detail


class Echo:
    def write(self, value): return value


class RawFactsExportView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        station = station_for(request.user, request=request, write=True)
        if request.query_params.get('station') and request.query_params['station'] != str(station.id): raise Http404
        start = query_date(request.query_params.get('start'))
        end = query_date(request.query_params.get('end'))
        if start > end:
            raise serializers.ValidationError({'end': 'End date must not precede start date.'})
        if (end - start).days > 366:
            raise serializers.ValidationError({'end': 'Export ranges are limited to 367 days.'})
        stage = request.query_params.get('stage')
        if stage and stage not in ('operational', 'financial'):
            raise serializers.ValidationError({'stage': 'Use operational or financial.'})
        revisions = official_revisions(station, include_unreviewed=True).filter(day__trading_date__range=(start, end)).select_related('day', 'day__station').order_by('day__trading_date', 'stage')
        if stage: revisions = revisions.filter(stage=stage)
        generated = timezone.now()
        if request.query_params.get('export_format') == 'csv':
            def rows():
                writer = csv.writer(Echo())
                yield writer.writerow(['station_id', 'generated_at', 'trading_date', 'stage', 'revision_id', 'submitted_facts_json'])
                for rev in revisions.iterator():
                    yield writer.writerow([station.id, generated.isoformat(), rev.day.trading_date.isoformat(), rev.stage, rev.id,
                                           json.dumps(detail(rev), cls=DjangoJSONEncoder, sort_keys=True)])
            response = StreamingHttpResponse(rows(), content_type='text/csv; charset=utf-8')
            response['Content-Disposition'] = 'attachment; filename="submitted-facts.csv"'
            response['Cache-Control'] = 'private, no-store'
            response['X-Content-Type-Options'] = 'nosniff'
            return response
        if request.query_params.get('export_format') not in (None, 'json'):
            raise serializers.ValidationError({'export_format': 'Use json or csv.'})
        try:
            page = int(request.query_params.get('page', 1))
        except (ValueError, TypeError):
            raise serializers.ValidationError({'page': 'Use a positive page number.'})
        if page < 1: raise serializers.ValidationError({'page': 'Use a positive page number.'})
        count = revisions.count()
        response=Response({'station': station.id, 'start': start, 'end': end, 'generated_at': generated,
                         'count': count, 'page': page, 'page_size': 50,
                         'results': [detail(rev) for rev in revisions[(page-1)*50:page*50]]})
        response['Cache-Control']='private, no-store'
        return response
