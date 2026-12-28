"""Station-owner alert review, detection and notification configuration."""
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..models import OperationalAlert, AlertReview, NotificationRecipient, NotificationRecipientChange, NotificationOutbox
from ..services.alerts import refresh_day
from .business_dates import BusinessDateField, inclusive_dates
from .foundation import lock_authorized_station, query_date, station_for


def detail(row):
    return {'id':row.id,'trading_date':row.trading_date,'kind':row.kind,'subject':row.subject,'details':row.details,
            'active':row.active,'generation':row.generation,'review_status':row.review_status,
            'created_at':row.created_at,'updated_at':row.updated_at,
            'reviews':list(row.reviews.order_by('id').values('id','actor_id','action','reason','recorded_at'))}


class AlertListView(APIView):
    permission_classes=[IsAuthenticated]
    def get(self, request):
        station=station_for(request.user,request=request,review=True)
        if request.user.role not in ('owner','supervisor'): raise Http404
        if request.query_params.get('station') and request.query_params['station'] != str(station.id): raise Http404
        rows=OperationalAlert.objects.filter(station=station).prefetch_related('reviews').order_by('-trading_date','-id')
        if station.operational_cutover:
            rows = rows.filter(trading_date__gte=station.operational_cutover).exclude(kind='banking')
        if request.query_params.get('start'): rows=rows.filter(trading_date__gte=query_date(request.query_params['start']))
        if request.query_params.get('end'): rows=rows.filter(trading_date__lte=query_date(request.query_params['end']))
        if request.query_params.get('active') in ('true','false'): rows=rows.filter(active=request.query_params['active']=='true')
        if request.query_params.get('kind'): rows=rows.filter(kind=request.query_params['kind'])
        if request.query_params.get('product'):
            product=request.query_params['product']
            if product not in ('PMS','AGO'): raise serializers.ValidationError({'product':'Use PMS or AGO.'})
            rows=rows.filter(Q(details__product=product) | Q(subject=product))
        if request.query_params.get('review_status'):
            if request.query_params['review_status'] not in ('unreviewed','acknowledged','resolved'): raise serializers.ValidationError({'review_status':'Invalid review status.'})
            rows=rows.filter(review_status=request.query_params['review_status'])
        try: page=int(request.query_params.get('page','1'))
        except ValueError: raise serializers.ValidationError({'page':'Use a positive integer.'})
        if page<1: raise serializers.ValidationError({'page':'Use a positive integer.'})
        return Response({'count':rows.count(),'page':page,'page_size':50,'results':[detail(row) for row in rows[(page-1)*50:page*50]]})

    def post(self, request):
        station=station_for(request.user,request=request,review=True)
        if request.user.role not in ('owner','supervisor'): raise Http404
        class Input(serializers.Serializer):
            start=BusinessDateField()
            end=BusinessDateField()
        form=Input(data=request.data); form.is_valid(raise_exception=True)
        start,end=form.validated_data['start'],form.validated_data['end']
        if end<start or (end-start).days>30: raise serializers.ValidationError({'end':'Specify at most 31 days.'})
        for day in inclusive_dates(start, end):
            refresh_day(station, day, request.user)
        return Response({'start':start,'end':end,'refreshed':(end-start).days+1})


class AlertReviewView(APIView):
    permission_classes=[IsAuthenticated]
    def post(self, request, alert_id):
        station=station_for(request.user,request=request,review=True)
        if request.user.role not in ('owner','supervisor'): raise Http404
        class Input(serializers.Serializer):
            action=serializers.ChoiceField(choices=['acknowledge','resolve'])
            reason=serializers.CharField(allow_blank=False,trim_whitespace=True)
            idempotency_key=serializers.UUIDField()
        form=Input(data=request.data); form.is_valid(raise_exception=True); data=form.validated_data
        with transaction.atomic():
            lock_authorized_station(request, station, review=True)
            alert=OperationalAlert.objects.filter(pk=alert_id,station=station).first()
            if not alert: raise Http404
            existing=alert.reviews.filter(request_key=data['idempotency_key']).first()
            if existing:
                if existing.actor_id!=request.user.id or existing.action!=data['action'] or existing.reason!=data['reason']:
                    raise serializers.ValidationError({'idempotency_key':'Key belongs to another request or actor.'})
                return Response({'id':existing.id,'replayed':True,'alert':detail(alert)})
            # A price change is a past event that no correction can undo, so any review closes it.
            if data['action']=='resolve' and alert.active and alert.kind!='price_change':
                raise serializers.ValidationError({'action':'The detected condition is still active; acknowledge it or correct the underlying data first.'})
            event=AlertReview.objects.create(alert=alert,actor=request.user,action=data['action'],reason=data['reason'],request_key=data['idempotency_key'])
            alert.review_status='acknowledged' if data['action']=='acknowledge' else 'resolved'
            if alert.kind=='price_change': alert.active=False
            alert.save(update_fields=['review_status','active','updated_at'])
        return Response({'id':event.id,'replayed':False,'alert':detail(alert)},status=201)


class NotificationRecipientView(APIView):
    permission_classes=[IsAuthenticated]
    def get(self,request):
        station=station_for(request.user,request=request,write=True)
        return Response(list(NotificationRecipient.objects.filter(station=station).order_by('id').values('id','email','active','changed_by_id','changed_at')))
    def post(self,request):
        station=station_for(request.user,request=request,write=True)
        class Input(serializers.Serializer):
            email=serializers.EmailField()
            active=serializers.BooleanField()
            reason=serializers.CharField(allow_blank=False,trim_whitespace=True)
        form=Input(data=request.data); form.is_valid(raise_exception=True); data=form.validated_data
        with transaction.atomic():
            lock_authorized_station(request, station)
            row,created=NotificationRecipient.objects.get_or_create(station=station,email=data['email'],defaults={'active':data['active'],'changed_by':request.user})
            if not created and row.active==data['active']:
                previous=row.changes.order_by('-id').first()
                if previous and previous.actor_id==request.user.id and previous.reason==data['reason']:
                    return Response({'id':row.id,'active':row.active,'replayed':True})
                raise serializers.ValidationError({'active':'Recipient already has this state.'})
            if not created:
                row.active=data['active']; row.changed_by=request.user; row.save(update_fields=['active','changed_by','changed_at'])
            NotificationRecipientChange.objects.create(recipient=row,actor=request.user,active=row.active,reason=data['reason'])
        return Response({'id':row.id,'active':row.active,'replayed':False},status=201 if created else 200)


class NotificationOutboxView(APIView):
    permission_classes=[IsAuthenticated]
    def get(self,request):
        station=station_for(request.user,request=request,write=True)
        rows=NotificationOutbox.objects.filter(alert__station=station).order_by('-id')[:500]
        return Response(list(rows.values('id','alert_id','recipient_id','generation','status','attempts','last_error','created_at','attempted_at','sent_at')))
