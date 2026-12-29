"""What an owner controls directly: setup, the first day, people and the activity log."""
from datetime import timedelta

from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.http import Http404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import (Nozzle, OrganizationMembership, ProductPrice, Pump, PumpTankMapping, SecurityEvent, StageRevision, StationAssignment,
                      Tank, User, VerifiedOpening)
from ..services import start_date
from ..services.access import can_access_station
from ..services.activity import KINDS, activity, station_people
from ..services.security_audit import emit
from ..services.stage_deadlines import LAGOS
from .access_admin import membership_for
from .business_dates import BusinessDateField, query_date
from .foundation import lock_authorized_station, protect_results, station_for

STAFF = (User.Role.MANAGER, User.Role.SUPERVISOR)
today = lambda: timezone.localdate(timezone=LAGOS)


def owner_station(request):
    return station_for(request.user, request=request, write=True)


class SetupView(APIView):
    """What the station still needs before, and after, it starts."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        station = owner_station(request)
        tanks = Tank.objects.filter(station=station, active=True).order_by('id')
        pumps = Pump.objects.filter(station=station, active=True).order_by('id')
        nozzles = Nozzle.objects.filter(pump__station=station, pump__active=True, active=True)
        in_use = sorted({*tanks.values_list('product_type', flat=True), *pumps.values_list('product_type', flat=True)})
        prices = []
        for product in in_use:
            for kind in ProductPrice.Kind.values:
                row = (ProductPrice.objects.filter(station=station, product_type=product, kind=kind, is_current=True, effective_from__lte=today())
                       .order_by('-effective_from', '-id').first())
                prices.append({'product_type': product, 'kind': kind, 'amount': row and row.amount, 'effective_from': row and row.effective_from})
        # The dated link is the one calculations use; the pump's own field may be blank.
        linked = set(PumpTankMapping.objects.filter(pump__station=station, is_current=True, effective_from__lte=today()).values_list('pump_id', flat=True))
        with_nozzle = set(nozzles.values_list('pump_id', flat=True))
        staff = [user for user in station_people(station).filter(role=User.Role.MANAGER) if can_access_station(user, station)]
        return Response({
            'start_date': station.operational_cutover,
            'tanks': tanks.count(), 'pumps': pumps.count(), 'nozzles': nozzles.count(),
            'pumps_without_tank': [pump.label for pump in pumps if pump.id not in linked],
            'pumps_without_nozzle': [pump.label for pump in pumps if pump.id not in with_nozzle],
            'tanks_without_size': [tank.label for tank in tanks if not tank.capacity],
            'prices': prices, 'managers': len(staff),
        })


class StartView(APIView):
    """Enter every first reading and start the station, together or not at all."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        station = owner_station(request)
        day = query_date(request.query_params.get('date') or str(today()))
        config = start_date.equipment_on(station, day)
        saved = {}
        if config:
            for row in VerifiedOpening.objects.filter(trading_date=day, withdrawn_at__isnull=True).filter(
                    **{'nozzle_id__in': config.nozzle_ids}).order_by('id'):
                saved['nozzle', row.nozzle_id] = row.reading
            for row in VerifiedOpening.objects.filter(trading_date=day, tank_id__in=config.tank_ids).order_by('id'):
                saved['tank', row.tank_id] = row.reading
        named = start_date.names(config) if config else {'nozzles': [], 'tanks': []}
        later = start_date.records_from(station, day).select_related('day').order_by('day__trading_date')
        return Response({
            'date': day, 'start_date': station.operational_cutover, 'equipment_known': bool(config),
            'records_from_date': sorted({row.day.trading_date for row in later}),
            'nozzles': [{**row, 'reading': saved.get(('nozzle', row['id']))} for row in named['nozzles']],
            'tanks': [{**row, 'reading': saved.get(('tank', row['id']))} for row in named['tanks']],
        })

    def post(self, request):
        station = owner_station(request)

        class Reading(serializers.Serializer):
            nozzle = serializers.IntegerField(required=False)
            tank = serializers.IntegerField(required=False)
            reading = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0)

            def validate(self, data):
                if ('nozzle' in data) == ('tank' in data):
                    raise serializers.ValidationError('Give one nozzle or one tank for each reading.')
                return data

        class Input(serializers.Serializer):
            date = BusinessDateField()
            readings = Reading(many=True)

        form = Input(data=request.data)
        form.is_valid(raise_exception=True)
        day = form.validated_data['date']
        if day > today() + timedelta(days=1):
            raise serializers.ValidationError({'date': 'Choose today, tomorrow or an earlier day. The readings must already have been taken.'})
        with transaction.atomic():
            station = lock_authorized_station(request, station, write=True)
            if station.operational_cutover:
                raise serializers.ValidationError({'detail': f'This station already started on {station.operational_cutover}.'})
            config = start_date.equipment_on(station, day)
            if not config:
                raise serializers.ValidationError({'date': 'The pumps and tanks were added to Omesh after this date. Choose a later date.'})
            if start_date.records_from(station, day).exists():
                raise serializers.ValidationError({'date': 'A daily record was already started on or after this date. Choose a later date.'})
            protect_results(station, day)
            allowed = {'nozzle': set(config.nozzle_ids), 'tank': set(config.tank_ids)}
            for row in form.validated_data['readings']:
                kind = 'nozzle' if 'nozzle' in row else 'tank'
                if row[kind] not in allowed[kind]:
                    raise serializers.ValidationError({'readings': f'That {kind} was not in use on this date.'})
                same = VerifiedOpening.objects.filter(trading_date=day, withdrawn_at__isnull=True, **{f'{kind}_id': row[kind]}).order_by('-id').first()
                if not same or same.reading != row['reading']:
                    VerifiedOpening.objects.create(trading_date=day, reading=row['reading'], verified_by=request.user,
                                                   reason='First reading, entered when the station started', **{f'{kind}_id': row[kind]})
            try:
                start_date.start(station, day)
            except start_date.NotReady as exc:
                missing = sum(len(ids) for _, ids in start_date.missing_openings(config, day))
                raise serializers.ValidationError({'readings': f'{missing} reading{"" if missing == 1 else "s"} still missing. Enter every pump and tank.'} if missing else {'detail': str(exc)})
            emit('station.started', 'success', actor=request.user, station=station, metadata={'start_date': str(day)})
        return Response({'start_date': day}, status=201)


class ActivityView(APIView):
    permission_classes = [IsAuthenticated]
    page_size = 50

    def get(self, request):
        station = owner_station(request)
        query = request.query_params
        end = query_date(query['end']) if query.get('end') else today()
        start = query_date(query['start']) if query.get('start') else end - timedelta(days=29)
        if start > end or (end - start).days > 92:
            raise serializers.ValidationError({'start': 'Choose up to three months, with the first day before the last.'})
        if query.get('kind') and query['kind'] not in KINDS:
            raise serializers.ValidationError({'kind': 'Choose one of: ' + ', '.join(KINDS)})
        try:
            page = int(query.get('page', '1'))
            person = int(query['person']) if query.get('person') else None
        except ValueError:
            raise serializers.ValidationError({'detail': 'Use whole numbers for the page and person.'})
        if page < 1:
            raise serializers.ValidationError({'page': 'Use a positive integer.'})
        rows = activity(station, start, end, person=person, kind=query.get('kind') or None)
        response = Response({'count': len(rows), 'page': page, 'page_size': self.page_size, 'start': start, 'end': end,
                             'results': rows[(page - 1) * self.page_size:page * self.page_size]})
        response['Cache-Control'] = 'private, no-store'
        return response


def check_password(password, user):
    try:
        validate_password(password, user)
    except DjangoValidationError as exc:
        raise serializers.ValidationError({'password': exc.messages})


def person_row(user, station, seen, sent):
    return {'id': user.id, 'username': user.username, 'name': user.get_full_name(), 'role': user.role, 'active': can_access_station(user, station),
            'last_signed_in': seen.get(user.id) or user.last_login, 'last_record_sent': sent.get(user.id), 'can_change': user.role in STAFF and not (user.is_staff or user.is_superuser)}


class PeopleView(APIView):
    """The station's own people. Owners add managers and reviewers, never other owners."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        station = owner_station(request)
        people = station_people(station).order_by('id')
        seen = dict(SecurityEvent.objects.filter(actor__in=people, action='authentication.login').values_list('actor').annotate(last=Max('recorded_at')))
        sent = dict(StageRevision.objects.filter(day__station=station, submitted_at__isnull=False).values_list('submitted_by').annotate(last=Max('submitted_at')))
        response = Response([person_row(user, station, seen, sent) for user in people])
        response['Cache-Control'] = 'private, no-store'
        return response

    def post(self, request):
        station = owner_station(request)

        class Input(serializers.Serializer):
            username = serializers.CharField(max_length=150, validators=[UnicodeUsernameValidator()])
            name = serializers.CharField(max_length=150, required=False, allow_blank=True)
            role = serializers.ChoiceField(choices=[(role.value, role.label) for role in STAFF])
            password = serializers.CharField(max_length=4096, trim_whitespace=False, write_only=True)

        form = Input(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        with transaction.atomic():
            station = lock_authorized_station(request, station, write=True)
            user = User(username=data['username'], first_name=data.get('name', ''), role=data['role'], station=station)
            check_password(data['password'], user)
            if User.objects.filter(username__iexact=user.username).exists():
                raise serializers.ValidationError({'username': 'This username is taken. Choose another.'})
            user.set_password(data['password'])
            try:
                with transaction.atomic():
                    user.save()
            except IntegrityError:
                raise serializers.ValidationError({'username': 'This username is taken. Choose another.'})
            if station.organization_id:
                membership_for(station.organization, user)
                StationAssignment.objects.create(station=station, user=user, role=user.role)
            emit('member.created', 'success', actor=request.user, station=station, resource_type='user', resource_id=user.id,
                 metadata={'subject_user_id': user.id, 'role': user.role})
            user.refresh_from_db()
        return Response(person_row(user, station, {}, {}), status=201)


class PersonView(APIView):
    """Set a new password for, switch off or switch on one of the station's managers or reviewers."""
    permission_classes = [IsAuthenticated]

    def post(self, request, user_id):
        station = owner_station(request)

        class Input(serializers.Serializer):
            action = serializers.ChoiceField(choices=['password', 'off', 'on'])
            password = serializers.CharField(max_length=4096, trim_whitespace=False, write_only=True, required=False)

        form = Input(data=request.data)
        form.is_valid(raise_exception=True)
        action, password = form.validated_data['action'], form.validated_data.get('password')
        with transaction.atomic():
            station = lock_authorized_station(request, station, write=True)
            known = station_people(station).filter(pk=user_id, role__in=STAFF, is_staff=False, is_superuser=False).values_list('id', flat=True)
            user = User.objects.select_for_update(no_key=True).filter(pk__in=list(known)).first()
            if user is None:
                raise Http404
            # Someone who also works elsewhere is not this owner's to change.
            elsewhere = StationAssignment.objects.filter(user=user, active=True).exclude(station=station).select_related('station__organization')
            if any(not can_access_station(request.user, row.station) for row in elsewhere) or (
                    OrganizationMembership.objects.filter(user=user, active=True).exclude(organization=station.organization_id).exists()):
                raise serializers.ValidationError({'detail': 'This person also works at a station you do not own, so their account cannot be changed here.'})
            if action == 'password':
                if not password:
                    raise serializers.ValidationError({'password': 'Enter the new password.'})
                check_password(password, user)
                user.set_password(password)
                user.save(update_fields=['password'])
            else:
                user.is_active = action == 'on'
                user.save(update_fields=['is_active'])
                if action == 'on' and station.organization_id:
                    membership_for(station.organization, user)
                    row, created = StationAssignment.objects.get_or_create(station=station, user=user, defaults={'role': user.role})
                    if not created and not (row.active and row.role == user.role):
                        row.active, row.role = True, user.role
                        row.save(update_fields=['active', 'role'])
            emit('member.' + action, 'success', actor=request.user, station=station, resource_type='user', resource_id=user.id,
                 metadata={'subject_user_id': user.id, 'role': user.role})
            user = User.objects.get(pk=user.pk)
        return Response(person_row(user, station, {}, {}))


class OwnPasswordView(APIView):
    """Anyone signed in may change their own password by giving the present one."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        class Input(serializers.Serializer):
            current = serializers.CharField(max_length=4096, trim_whitespace=False, write_only=True)
            password = serializers.CharField(max_length=4096, trim_whitespace=False, write_only=True)

        form = Input(data=request.data)
        form.is_valid(raise_exception=True)
        with transaction.atomic():
            user = User.objects.select_for_update(no_key=True).get(pk=request.user.pk)
            if not user.check_password(form.validated_data['current']):
                raise serializers.ValidationError({'current': 'That is not your present password.'})
            check_password(form.validated_data['password'], user)
            user.set_password(form.validated_data['password'])
            user.save(update_fields=['password'])
        # Other devices are signed out; this one stays signed in.
        update_session_auth_hash(request._request, user)
        return Response({'detail': 'Password changed.'})
