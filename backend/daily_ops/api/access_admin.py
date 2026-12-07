"""Explicit, audited organisation onboarding and station access changes."""
import hashlib
import json
from django.db import models, transaction
from django.http import Http404
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ..models import AccessAdministrationEvent, Organization, OrganizationMembership, Station, StationAssignment, User
from ..services.access import can_access_station, platform_admin
from ..services.security_audit import emit
from .foundation import lock_authorized_station, station_for


def platform_request(request):
    if not platform_admin(request.user):
        return False
    if 'X-Station-ID' in request.headers:
        raise Http404
    return True


# Access writes lock organisation, stations, accounts, then grants.
# Non-key writes must coexist with deferred security-audit foreign-key checks.
def lock_platform_actor(request):
    actor = User.objects.select_for_update(no_key=True).get(pk=request.user.pk)
    if not platform_admin(actor) or actor.access_version != request.user.access_version:
        raise Http404
    return actor


def fingerprint(action, data):
    return hashlib.sha256(json.dumps({'action':action,'data':data},sort_keys=True,default=str,separators=(',',':')).encode()).hexdigest()


def replay(actor, key, expected):
    event=AccessAdministrationEvent.objects.filter(request_key=key).first()
    if event and (event.actor_id!=actor.id or event.fingerprint!=expected):
        raise serializers.ValidationError({'idempotency_key':'Key belongs to a different request or actor.'})
    return event


def membership_for(organization, user):
    member=OrganizationMembership.objects.filter(organization=organization,user=user).first()
    if member and not member.active:
        if StationAssignment.objects.filter(user=user,station__organization=organization,active=True).exists():
            raise serializers.ValidationError({'user':'Inactive membership has active old station assignments; deactivate those explicitly before reactivation.'})
        member.active=True; member.role=user.role; member.save(update_fields=['active','role'])
    elif member and member.role!=user.role:
        member.role=user.role; member.save(update_fields=['role'])
    elif not member:
        member=OrganizationMembership.objects.create(organization=organization,user=user,role=user.role)
    return member


class OrganizationsView(APIView):
    permission_classes=[IsAuthenticated]
    def get(self,request):
        if not request.user.is_active: raise Http404
        if platform_request(request): rows=Organization.objects.all()
        else: rows=Organization.objects.filter(active=True,memberships__user=request.user,memberships__active=True,memberships__role=request.user.role).distinct()
        return Response(list(rows.order_by('id').values('id','name','active','created_at')))

    def post(self,request):
        if not platform_request(request): raise Http404
        class Input(serializers.Serializer):
            name=serializers.CharField(max_length=150,allow_blank=False,trim_whitespace=True)
            reason=serializers.CharField(allow_blank=False,trim_whitespace=True)
            idempotency_key=serializers.UUIDField()
        form=Input(data=request.data); form.is_valid(raise_exception=True); data=form.validated_data
        digest=fingerprint('organization.create',data)
        with transaction.atomic():
            lock_platform_actor(request)
            existing=replay(request.user,data['idempotency_key'],digest)
            if existing: return Response({'id':existing.organization_id,'replayed':True})
            organization=Organization.objects.create(name=data['name'])
            emit('organization.created','success',actor=request.user,organization=organization,resource_type='organization',resource_id=organization.id)
            AccessAdministrationEvent.objects.create(actor=request.user,organization=organization,action='organization.create',reason=data['reason'],request_key=data['idempotency_key'],fingerprint=digest)
        return Response({'id':organization.id,'name':organization.name,'replayed':False},status=201)


class AttachStationView(APIView):
    permission_classes=[IsAuthenticated]
    def post(self,request,organization_id,station_id):
        if not platform_request(request): raise Http404
        class Grant(serializers.Serializer):
            user_id=serializers.IntegerField(min_value=1)
            role=serializers.ChoiceField(choices=User.Role.choices)
        class Input(serializers.Serializer):
            grants=Grant(many=True,allow_empty=True)
            reason=serializers.CharField(allow_blank=False,trim_whitespace=True)
            idempotency_key=serializers.UUIDField()
            def validate_grants(self,grants):
                ids=[g['user_id'] for g in grants]
                if len(ids)!=len(set(ids)): raise serializers.ValidationError('Duplicate users are not allowed.')
                if len(ids)>500: raise serializers.ValidationError('At most 500 grants are allowed.')
                return grants
        form=Input(data=request.data); form.is_valid(raise_exception=True); data=form.validated_data
        digest=fingerprint('station.attach',{'organization_id':organization_id,'station_id':station_id,**data})
        with transaction.atomic():
            organization=Organization.objects.select_for_update(no_key=True).filter(pk=organization_id,active=True).first()
            station=Station.objects.select_for_update(no_key=True).filter(pk=station_id).first()
            if not station or not organization: raise Http404
            lock_platform_actor(request)
            existing=replay(request.user,data['idempotency_key'],digest)
            if existing: return Response({'id':existing.id,'station':station.id,'replayed':True})
            if station.organization_id is not None: raise serializers.ValidationError({'station':'Station already belongs to an organisation; reassignment requires a separate reviewed process.'})
            ids=[g['user_id'] for g in data['grants']]
            users={u.id:u for u in User.objects.select_for_update(no_key=True).filter(id__in=ids, is_superuser=False).order_by('pk')}
            if len(users)!=len(ids) or any(not users[g['user_id']].is_active or users[g['user_id']].is_superuser or users[g['user_id']].role!=g['role'] for g in data['grants']):
                raise serializers.ValidationError({'grants':'Every user must be active, non-superuser and have the stated role.'})
            legacy=set(User.objects.filter(station=station,is_active=True,role__in=User.Role.values,is_superuser=False).values_list('id',flat=True))
            if not legacy.issubset(ids):
                raise serializers.ValidationError({'grants':'Explicit grants are required for every active legacy station user before association.'})
            station.organization=organization; station.save(update_fields=['organization'])
            for grant in data['grants']:
                user=users[grant['user_id']]
                membership_for(organization,user)
                assignment,created=StationAssignment.objects.get_or_create(station=station,user=user,defaults={'role':user.role,'active':True})
                if not created:
                    assignment.role=user.role; assignment.active=True; assignment.save(update_fields=['role','active'])
            emit('organization.station_attached','success',actor=request.user,station=station,resource_type='station',resource_id=station.id,metadata={'grant_count':len(ids)})
            event=AccessAdministrationEvent.objects.create(actor=request.user,organization=organization,station=station,action='station.attach',reason=data['reason'],request_key=data['idempotency_key'],fingerprint=digest,details={'granted_user_ids':ids})
        return Response({'id':event.id,'station':station.id,'replayed':False},status=201)


class StationAccessView(APIView):
    permission_classes=[IsAuthenticated]
    def authorized(self,request,station_id):
        if platform_request(request):
            station=Station.objects.filter(pk=station_id,organization__active=True).first()
        else:
            station=station_for(request.user,request=request,write=True)
            if station.id!=station_id: raise Http404
        if not station or not station.organization_id: raise Http404
        return station

    def get(self,request,station_id):
        station=self.authorized(request,station_id)
        rows=StationAssignment.objects.filter(station=station).select_related('user').order_by('id')
        return Response([{'id':row.id,'user_id':row.user_id,'username':row.user.username,'role':row.role,'active':row.active,'account_active':row.user.is_active} for row in rows])

    def post(self,request,station_id):
        station=self.authorized(request,station_id)
        class Input(serializers.Serializer):
            user_id=serializers.IntegerField(min_value=1)
            action=serializers.ChoiceField(choices=['grant','revoke'])
            reason=serializers.CharField(allow_blank=False,trim_whitespace=True)
            idempotency_key=serializers.UUIDField()
        form=Input(data=request.data); form.is_valid(raise_exception=True); data=form.validated_data
        digest=fingerprint('station.access',{'station_id':station_id,**data})
        with transaction.atomic():
            organization=Organization.objects.select_for_update(no_key=True).filter(pk=station.organization_id,active=True).first()
            if not organization: raise Http404
            station=Station.objects.select_for_update(no_key=True).get(pk=station.id)
            if station.organization_id!=organization.id: raise Http404
            if platform_request(request):
                lock_platform_actor(request)
            else:
                lock_authorized_station(request, station, write=True)
            existing=replay(request.user,data['idempotency_key'],digest)
            if existing: return Response({'id':existing.id,'replayed':True})
            users=User.objects.select_for_update(no_key=True, of=('self',)).filter(pk=data['user_id'], is_superuser=False)
            if not platform_request(request):
                users=users.filter(organization_memberships__organization=station.organization,
                                   organization_memberships__active=True,
                                   organization_memberships__role=models.F('role')).exclude(role=User.Role.OWNER)
            user=users.first()
            if not user or user.is_superuser or user.role not in User.Role.values: raise Http404
            if user.role==User.Role.OWNER and not platform_request(request): raise Http404
            row=StationAssignment.objects.filter(station=station,user=user).first()
            before=bool(row and row.active and row.role==user.role)
            if data['action']=='grant':
                if not user.is_active: raise serializers.ValidationError({'user_id':'Inactive accounts cannot receive access.'})
                if before: raise serializers.ValidationError({'action':'User already has this station grant.'})
                membership_for(station.organization,user)
                if row:
                    row.active=True; row.role=user.role; row.save(update_fields=['active','role'])
                else:
                    row=StationAssignment.objects.create(station=station,user=user,role=user.role,active=True)
            else:
                if not row or not row.active: raise serializers.ValidationError({'action':'No active station grant exists.'})
                row.active=False; row.save(update_fields=['active'])
            emit('access.station_'+data['action'],'success',actor=request.user,station=station,resource_type='user',resource_id=user.id,
                 metadata={'subject_user_id':user.id,'role':user.role,'active':row.active})
            event=AccessAdministrationEvent.objects.create(actor=request.user,organization=station.organization,station=station,subject=user,
                action='station.'+data['action'],reason=data['reason'],request_key=data['idempotency_key'],fingerprint=digest,
                details={'before':before,'after':row.active,'role':user.role})
        return Response({'id':event.id,'user_id':user.id,'active':row.active,'replayed':False},status=201)


class OrganizationMemberDeactivateView(APIView):
    permission_classes=[IsAuthenticated]
    def post(self,request,organization_id,user_id):
        privileged=platform_request(request)
        if not privileged:
            selected=station_for(request.user,request=request,write=True)
            if selected.organization_id!=organization_id: raise Http404
        class Input(serializers.Serializer):
            reason=serializers.CharField(allow_blank=False,trim_whitespace=True)
            idempotency_key=serializers.UUIDField()
        form=Input(data=request.data); form.is_valid(raise_exception=True); data=form.validated_data
        digest=fingerprint('organization.deactivate_member',{'organization_id':organization_id,'user_id':user_id,**data})
        with transaction.atomic():
            organization=Organization.objects.select_for_update(no_key=True).filter(pk=organization_id,active=True).first()
            if not organization: raise Http404
            list(Station.objects.select_for_update(no_key=True).filter(organization=organization).order_by('id').values_list('id',flat=True))
            actor=User.objects.select_for_update(no_key=True).get(pk=request.user.id)
            if actor.access_version != request.user.access_version:
                raise Http404
            if not platform_admin(actor):
                selected=station_for(actor,request=request,write=True)
                if selected.organization_id!=organization.id: raise Http404
            existing=replay(actor,data['idempotency_key'],digest)
            if existing: return Response({'id':existing.id,'replayed':True})
            subjects = User.objects.select_for_update(no_key=True).filter(pk=user_id, is_superuser=False)
            if not platform_admin(actor):
                subjects = subjects.exclude(role=User.Role.OWNER)
            subject = subjects.first()
            if subject is None:
                raise Http404
            member = OrganizationMembership.objects.select_for_update(no_key=True).filter(organization=organization, user=subject).first()
            if not member:
                raise Http404
            if not member.active: raise serializers.ValidationError({'detail':'Membership is already inactive.'})
            assignments = list(StationAssignment.objects.select_for_update(no_key=True, of=('self',))
                               .filter(station__organization=organization, user=subject, active=True)
                               .select_related('station').order_by('station_id'))
            if not platform_admin(actor) and any(
                not can_access_station(actor, assignment.station) for assignment in assignments
            ):
                raise Http404
            for assignment in assignments:
                assignment.active=False; assignment.save(update_fields=['active'])
            member.active=False; member.save(update_fields=['active'])
            emit('access.organization_deactivate','success',actor=actor,organization=organization,resource_type='user',resource_id=member.user_id,
                 metadata={'subject_user_id':member.user_id,'revoked_station_count':len(assignments)})
            event=AccessAdministrationEvent.objects.create(actor=actor,organization=organization,subject=subject,action='organization.deactivate',
                reason=data['reason'],request_key=data['idempotency_key'],fingerprint=digest,details={'revoked_station_ids':[item.station_id for item in assignments]})
        return Response({'id':event.id,'user_id':user_id,'revoked_stations':len(assignments),'replayed':False},status=201)


class OrganizationStateView(APIView):
    permission_classes=[IsAuthenticated]
    def post(self,request,organization_id):
        if not platform_request(request): raise Http404
        class Input(serializers.Serializer):
            active=serializers.BooleanField()
            reason=serializers.CharField(allow_blank=False,trim_whitespace=True)
            idempotency_key=serializers.UUIDField()
        form=Input(data=request.data); form.is_valid(raise_exception=True); data=form.validated_data
        digest=fingerprint('organization.state',{'organization_id':organization_id,**data})
        with transaction.atomic():
            organization=Organization.objects.select_for_update(no_key=True).filter(pk=organization_id).first()
            if not organization: raise Http404
            list(Station.objects.select_for_update(no_key=True).filter(organization=organization)
                 .order_by('id').values_list('id', flat=True))
            actor = lock_platform_actor(request)
            existing=replay(actor,data['idempotency_key'],digest)
            if existing: return Response({'id':existing.id,'active':existing.details['after'],'replayed':True})
            if organization.active==data['active']: raise serializers.ValidationError({'active':'Organization already has this state.'})
            before=organization.active; organization.active=data['active']; organization.save(update_fields=['active'])
            emit('organization.state_changed','success',actor=actor,organization=organization,resource_type='organization',resource_id=organization.id,
                 metadata={'before':before,'after':organization.active})
            event=AccessAdministrationEvent.objects.create(actor=actor,organization=organization,action='organization.state',reason=data['reason'],
                request_key=data['idempotency_key'],fingerprint=digest,details={'before':before,'after':organization.active})
        return Response({'id':event.id,'active':organization.active,'replayed':False},status=201)
