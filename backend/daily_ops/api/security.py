"""Read-only, tenant-scoped security events and platform monitoring."""
from datetime import timedelta
from django.conf import settings
from django.db.models import Count, Exists, OuterRef
from django.http import Http404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..models import SecurityEvent
from ..services.access import platform_admin
from .foundation import query_date, station_for


class SecurityEventsView(APIView):
    permission_classes=[IsAuthenticated]
    platform=False

    def get(self,request):
        if self.platform:
            if not platform_admin(request.user) or 'X-Station-ID' in request.headers:
                raise Http404
            rows=SecurityEvent.objects.all()
        else:
            station=station_for(request.user,request=request,write=True)
            rows=SecurityEvent.objects.filter(station=station,organization_id=station.organization_id)
        if request.query_params.get('start'): rows=rows.filter(recorded_at__date__gte=query_date(request.query_params['start']))
        if request.query_params.get('end'): rows=rows.filter(recorded_at__date__lte=query_date(request.query_params['end']))
        if request.query_params.get('action'): rows=rows.filter(action=request.query_params['action'][:80])
        if request.query_params.get('outcome'): rows=rows.filter(outcome=request.query_params['outcome'][:24])
        try: page=int(request.query_params.get('page','1'))
        except ValueError: raise serializers.ValidationError({'page':'Use a positive integer.'})
        if page<1: raise serializers.ValidationError({'page':'Use a positive integer.'})
        rows=rows.order_by('-recorded_at','-id')
        fields=('id','recorded_at','actor_id','actor_role','organization_id','station_id','action','resource_type',
                'resource_id','source_ip','user_agent','request_id','outcome','reason','http_status','metadata')
        response=Response({'count':rows.count(),'page':page,'page_size':50,'results':list(rows.values(*fields)[(page-1)*50:page*50])})
        response['Cache-Control']='private, no-store'
        return response


class PlatformSecurityEventsView(SecurityEventsView):
    platform=True


class SecurityMonitoringView(APIView):
    permission_classes=[IsAuthenticated]
    def get(self,request):
        if not platform_admin(request.user) or 'X-Station-ID' in request.headers:
            raise Http404
        since=timezone.now()-timedelta(minutes=getattr(settings,'SECURITY_MONITOR_WINDOW_MINUTES',15))
        threshold=max(1,getattr(settings,'SECURITY_MONITOR_THRESHOLD',5))
        failed=(SecurityEvent.objects.filter(action='authentication.failed',recorded_at__gte=since)
                .exclude(source_ip__isnull=True).values('source_ip').annotate(count=Count('id')).filter(count__gte=threshold).order_by('-count')[:100])
        denied=(SecurityEvent.objects.filter(action='request.end',outcome='not_found_or_denied',recorded_at__gte=since)
                .exclude(source_ip__isnull=True).values('source_ip').annotate(count=Count('id')).filter(count__gte=threshold).order_by('-count')[:100])
        exports=(SecurityEvent.objects.filter(action='request.end',outcome__in=['success','stream_started'],recorded_at__gte=since,
                 resource_type__in=['PeriodReportExportView','AuditExportView','RawFactsExportView'])
                 .exclude(actor__isnull=True).values('actor_id').annotate(count=Count('id')).filter(count__gte=threshold).order_by('-count')[:100])
        changes=(SecurityEvent.objects.filter(action__in=['account.access_changed','access.permission_changed','access.grant_changed','access.grant_deleted'],recorded_at__gte=since)
                 .values('action').annotate(count=Count('id')).order_by('action'))
        endings=SecurityEvent.objects.filter(action='request.end',request_id=OuterRef('request_id'))
        dangling=(SecurityEvent.objects.filter(action='request.start',recorded_at__gte=since,recorded_at__lt=timezone.now()-timedelta(minutes=1))
                  .annotate(has_end=Exists(endings)).filter(has_end=False).count())
        return Response({'since':since,'threshold':threshold,'failed_logins':list(failed),'denied_or_missing_requests':list(denied),
                         'frequent_exports':list(exports),'access_changes':list(changes),'unfinished_audit_requests':dangling,
                         'interpretation':'Signals require review; they are not proof of malicious activity.'})
