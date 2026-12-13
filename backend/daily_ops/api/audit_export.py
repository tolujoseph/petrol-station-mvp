"""Station-owner historical business-fact and correction export."""
import csv
import json
from django.core.serializers.json import DjangoJSONEncoder
from django.http import Http404, StreamingHttpResponse
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..models import StageRevision, BankDeposit, FinancialAmbiguityResolution, FinancialCorrectionReview, AccountingMonthEvent, AlertReview
from ..services.financial_review import review_detail
from .banking import detail as deposit_detail
from .financial_resolution import resolution_detail
from .foundation import query_date, station_for
from .raw_export import Echo
from .stages import detail as stage_detail


class AuditExportView(APIView):
    permission_classes=[IsAuthenticated]

    def get(self,request):
        station=station_for(request.user,request=request,write=True)
        if request.query_params.get('station') and request.query_params['station']!=str(station.id): raise Http404
        start,end=query_date(request.query_params.get('start')),query_date(request.query_params.get('end'))
        if end<start or (end-start).days>366: raise serializers.ValidationError({'end':'Specify a range of at most 367 days.'})
        kind=request.query_params.get('kind')
        kinds=('stage','deposit','ambiguity','financial_review','month','alert_review')
        if kind and kind not in kinds: raise serializers.ValidationError({'kind':'Invalid audit record type.'})
        indexes=[]
        def add(name, queryset, date_field):
            if kind and kind!=name: return
            for pk,day in queryset.values_list('pk',date_field): indexes.append((day,name,pk))
        dates=(start,end)
        add('stage',StageRevision.objects.filter(day__station=station,day__trading_date__range=dates,status__in=['submitted', 'proposed']),'day__trading_date')
        add('deposit',BankDeposit.objects.filter(Q(deposit_date__range=dates) | Q(allocations__trading_date__range=dates),station=station).distinct(),'deposit_date')
        add('ambiguity',FinancialAmbiguityResolution.objects.filter(station=station,revision__day__trading_date__range=dates),'revision__day__trading_date')
        add('financial_review',FinancialCorrectionReview.objects.filter(revision__day__station=station,revision__day__trading_date__range=dates),'revision__day__trading_date')
        add('month',AccountingMonthEvent.objects.filter(station=station,month__range=(start.replace(day=1),end.replace(day=1))),'month')
        add('alert_review',AlertReview.objects.filter(alert__station=station,alert__trading_date__range=dates),'alert__trading_date')
        indexes.sort(key=lambda row:(row[0],row[1],row[2]))
        def materialize(index):
            day,name,pk=index
            if name=='stage': payload=stage_detail(StageRevision.objects.select_related('day__station').get(pk=pk,day__station=station))
            elif name=='deposit': payload=deposit_detail(BankDeposit.objects.get(pk=pk,station=station))
            elif name=='ambiguity': payload=resolution_detail(FinancialAmbiguityResolution.objects.select_related('revision__day','result_calculation','previous_calculation').get(pk=pk,station=station))
            elif name=='financial_review': payload=review_detail(FinancialCorrectionReview.objects.select_related('revision__day__station','previous_revision').get(pk=pk,revision__day__station=station))
            elif name=='month': payload=AccountingMonthEvent.objects.filter(pk=pk,station=station).values('id','month','action','reason','actor_id','recorded_at','conditions').get()
            else: payload=AlertReview.objects.filter(pk=pk,alert__station=station).values('id','alert_id','actor_id','action','reason','recorded_at').get()
            return {'source_date':day,'kind':name,'id':pk,'record':payload}
        export_format=request.query_params.get('export_format','json')
        if export_format=='csv':
            if len(indexes)>10000: raise serializers.ValidationError({'detail':'Narrow the range; CSV exports allow at most 10,000 records.'})
            generated=timezone.now()
            def rows():
                writer=csv.writer(Echo()); yield writer.writerow(['station','generated_at_utc','source_date','kind','id','record_json'])
                for index in indexes:
                    item=materialize(index)
                    yield writer.writerow([station.id,generated.isoformat(),item['source_date'].isoformat(),item['kind'],item['id'],json.dumps(item['record'],cls=DjangoJSONEncoder,sort_keys=True)])
            response=StreamingHttpResponse(rows(),content_type='text/csv; charset=utf-8')
            response['Content-Disposition']='attachment; filename="station-business-audit.csv"'
            response['Cache-Control']='private, no-store'; response['X-Content-Type-Options']='nosniff'
            return response
        if export_format!='json': raise serializers.ValidationError({'export_format':'Use json or csv.'})
        try: page=int(request.query_params.get('page','1'))
        except ValueError: raise serializers.ValidationError({'page':'Use a positive integer.'})
        if page<1: raise serializers.ValidationError({'page':'Use a positive integer.'})
        response=Response({'station':station.id,'start':start,'end':end,'generated_at':timezone.now(),'count':len(indexes),
                         'page':page,'page_size':50,'results':[materialize(index) for index in indexes[(page-1)*50:page*50]]})
        response['Cache-Control']='private, no-store'
        return response
