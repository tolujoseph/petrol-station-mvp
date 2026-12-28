"""Request correlation and security audit independent of business payloads."""
import logging
import re
import uuid
from datetime import timedelta
from django.conf import settings
from django.http import JsonResponse
from django.urls import Resolver404, resolve
from django.utils import timezone
from config.request_context import request_id as log_request_id
from .models import SecurityEvent, Station, User
from .services.access import can_access_station
from .services.security_audit import emit, reset_request, set_request, source_ip

logger=logging.getLogger('daily_ops.security')
DATE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
ALLOWED = {
    'product':{'PMS','AGO'}, 'stage':{'operational','financial'},
    'group':{'daily','weekly','monthly','yearly','custom'},
    'active':{'true','false'}, 'review_status':{'unreviewed','acknowledged','resolved'},
    'report_type':{'period','inventory','alerts'}, 'export_format':{'json','csv','xlsx','pdf'},
    'status':{'pending','partially_deposited','deposited','overdue','unavailable'},
    'kind':{'stage','deposit','ambiguity','financial_review','month','alert_review','raw_physical',
            'adjusted_physical','stock_movement','delivery','low_inventory','expected_financial',
            'pump_financial','cash','financial_ambiguity','correction_review','banking','missing_submission','calculation_failure',
            'price_change','incomplete'},
}


def safe_filters(request):
    output={}
    for key in ('start','end'):
        value=request.GET.get(key,'')
        if DATE.fullmatch(value): output[key]=value
    for key, choices in ALLOWED.items():
        value=request.GET.get(key)
        if value in choices: output[key]=value
    page=request.GET.get('page','')
    if page.isdigit() and len(page)<=6: output['page']=page
    return output


def resource(request):
    try: match=resolve(request.path_info)
    except Resolver404: return 'unresolved',''
    name=getattr(getattr(match.func,'view_class',None),'__name__', '') or match.url_name or 'view'
    identifiers=[]
    for key,value in sorted(match.kwargs.items()):
        value=str(value)
        if key.endswith('_id') or key in ('pk','revision_id','tank_id','pump_id','month','trading_date'):
            if len(value)<=36 and re.fullmatch(r'[0-9a-fA-F-]+',value): identifiers.append(f'{key}={value}')
    return name,','.join(identifiers)[:100]


def authorized_scope(request, actor):
    if actor is None: return None
    raw=request.headers.get('X-Station-ID')
    try:
        station=Station.objects.select_related('organization').filter(pk=int(raw)).first() if raw is not None else actor.station
    except (TypeError,ValueError,AttributeError):
        return None
    return station if can_access_station(actor,station) else None


def semantic_action(resource_type, method):
    if resource_type in ('EvidenceDownloadView','EvidenceImageView','BankEvidenceDownloadView') and method=='GET':
        return 'evidence.read'
    if resource_type in ('PeriodReportExportView','AuditExportView','RawFactsExportView') and method=='GET':
        return 'report.export'
    if resource_type in ('SecurityEventsView','PlatformSecurityEventsView','SecurityMonitoringView') and method=='GET':
        return 'security_audit.read'
    if resource_type in ('PeriodReportView','DailyOversightView','InventoryView','PhysicalView','FinancialView','DailyResultListView','DiscrepancyReportView') and method=='GET':
        return 'report.read'
    if method in ('POST','PUT','PATCH','DELETE'):
        return 'resource.mutation'
    return 'resource.read'


class SecurityAuditMiddleware:
    def __init__(self,get_response): self.get_response=get_response

    def __call__(self,request):
        request.security_request_id=uuid.uuid4()
        token=set_request(request)
        log_token=log_request_id.set(request.security_request_id)
        try:
            return self.process(request)
        finally:
            log_request_id.reset(log_token)
            reset_request(token)

    def process(self,request):
        audited=request.path_info.startswith(('/api/','/api-auth/','/admin/'))
        prior=request.session.get('_auth_user_id') if hasattr(request,'session') else None
        authenticated=request.user.is_authenticated
        actor=request.user if authenticated else None
        if not audited:
            return self.get_response(request)
        station=authorized_scope(request,actor)
        resource_type,resource_id=resource(request)
        metadata={'method':request.method, 'filters':safe_filters(request)}
        try:
            if prior and not authenticated:
                previous=User.objects.filter(pk=prior).first()
                emit('session.revoked','success',actor=previous,reason='authentication_or_access_changed',request=request)
            emit('request.start','started',actor=actor,station=station,resource_type=resource_type,
                 resource_id=resource_id,metadata=metadata,request=request)
        except Exception:
            logger.error('security_audit_preflight_failed')
            response=JsonResponse({'detail':'Security audit is unavailable; retry later.'},status=503)
            response['X-Request-ID']=str(request.security_request_id)
            return response
        login_path=request.path_info in ('/api/auth/login/', '/api-auth/login/', '/admin/login/')
        limit=getattr(settings,'SECURITY_LOGIN_ATTEMPT_LIMIT',10)
        if login_path and request.method=='POST' and source_ip(request) and limit>0:
            window=timezone.now()-timedelta(seconds=getattr(settings,'SECURITY_LOGIN_WINDOW_SECONDS',300))
            failures=SecurityEvent.objects.filter(action='authentication.failed',source_ip=source_ip(request),recorded_at__gte=window).count()
            if failures>=limit:
                audit_failed=False
                try:
                    emit('authentication.rate_limited','denied',actor=actor,station=station,resource_type=resource_type,reason='failed_login_threshold',http_status=429,request=request)
                    emit('request.end','denied',actor=actor,station=station,resource_type=resource_type,resource_id=resource_id,reason='rate_limited',http_status=429,metadata=metadata,request=request)
                except Exception:
                    logger.error('security_audit_completion_failed'); audit_failed=True
                response=JsonResponse({'detail':'Too many attempts; retry later.'},status=429)
                if audit_failed: response['X-Security-Audit']='incomplete'
                response['X-Request-ID']=str(request.security_request_id)
                return response
        export_views=('PeriodReportExportView','AuditExportView','RawFactsExportView')
        export_limit=getattr(settings,'SECURITY_EXPORT_LIMIT_PER_HOUR',60)
        if actor and request.method=='GET' and resource_type in export_views and export_limit>0:
            since=timezone.now()-timedelta(hours=1)
            count=SecurityEvent.objects.filter(action='request.end',actor=actor,outcome__in=['success','stream_started'],resource_type__in=export_views,recorded_at__gte=since).count()
            if count>=export_limit:
                audit_failed=False
                try:
                    emit('export.rate_limited','denied',actor=actor,station=station,resource_type=resource_type,reason='export_threshold',http_status=429,request=request)
                    emit('request.end','denied',actor=actor,station=station,resource_type=resource_type,resource_id=resource_id,reason='rate_limited',http_status=429,metadata=metadata,request=request)
                except Exception:
                    logger.error('security_audit_completion_failed'); audit_failed=True
                response=JsonResponse({'detail':'Export limit reached; retry later.'},status=429)
                if audit_failed: response['X-Security-Audit']='incomplete'
                response['X-Request-ID']=str(request.security_request_id)
                return response
        try:
            response=self.get_response(request)
        except Exception:
            try: emit('request.end','failure',actor=actor,station=station,resource_type=resource_type,resource_id=resource_id,reason='unhandled_error',http_status=500,metadata=metadata,request=request)
            except Exception: logger.error('security_audit_completion_failed')
            raise
        outcome=('stream_started' if getattr(response,'streaming',False) else 'success') if response.status_code<400 else ('not_found_or_denied' if response.status_code in (401,403,404) else 'failure')
        action = semantic_action(resource_type, request.method)
        try:
            emit('request.end',outcome,actor=actor,station=station,resource_type=resource_type,
                 resource_id=resource_id,http_status=response.status_code,metadata=metadata,request=request)
            emit(action,outcome,actor=actor,station=station,resource_type=resource_type,
                 resource_id=resource_id,http_status=response.status_code,metadata=metadata,request=request)
        except Exception:
            logger.error('security_audit_completion_failed')
            if request.method in ('GET', 'HEAD') and response.status_code < 400:
                if response.streaming:
                    response.close()
                response = JsonResponse({'detail':'Security audit is unavailable; retry later.'}, status=503)
            response['X-Security-Audit']='incomplete'
        response['X-Request-ID']=str(request.security_request_id)
        return response
