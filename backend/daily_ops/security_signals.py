"""Authentication and access-lifecycle security events (no credentials logged)."""
from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from .models import Organization, OrganizationMembership, Station, StationAssignment, User
from .services.access import can_access_station
from .services.security_audit import emit


def actor_station(user):
    if user and user.station_id:
        station=user.station
        if can_access_station(user,station): return station
    return None


@receiver(user_logged_in)
def login_success(sender, request, user, **kwargs):
    emit('authentication.login','success',actor=user,station=actor_station(user),request=request)


@receiver(user_logged_out)
def logout_success(sender, request, user, **kwargs):
    emit('authentication.logout','success',actor=user,station=actor_station(user),request=request)


@receiver(user_login_failed)
def login_failure(sender, credentials, request, **kwargs):
    # Never record credentials, including usernames supplied in failed attempts.
    emit('authentication.failed','denied',reason='invalid_credentials',request=request)


@receiver(pre_save, sender=User)
def remember_user(sender, instance, **kwargs):
    fields=('role','station_id','is_active','is_staff','is_superuser','password')
    instance._security_previous = User.objects.filter(pk=instance.pk).values(*fields).first() if instance.pk else None


@receiver(post_save, sender=User)
def user_changed(sender, instance, created, raw=False, update_fields=None, **kwargs):
    if raw: return
    before=instance._security_previous
    if created:
        emit('account.created','success',station=instance.station,resource_type='user',resource_id=instance.pk,
             metadata={'subject_user_id':instance.pk,'role':instance.role,'active':instance.is_active})
    elif before is not None:
        fields = {'role', 'station_id', 'is_active', 'is_staff', 'is_superuser', 'password'}
        if update_fields is not None:
            fields.intersection_update('station_id' if name == 'station' else name for name in update_fields)
        changes={key:{'before':before[key],'after':getattr(instance,key)} for key in ('role','station_id','is_active','is_staff','is_superuser') if key in fields and before[key] != getattr(instance,key)}
        if 'password' in fields and before['password'] != instance.password: changes['password_changed']=True
        if changes:
            emit('account.access_changed','success',station=instance.station,resource_type='user',resource_id=instance.pk,
                 metadata={'subject_user_id':instance.pk,'changes':changes})


@receiver(post_save, sender=OrganizationMembership)
@receiver(post_save, sender=StationAssignment)
def grant_saved(sender, instance, created, raw=False, **kwargs):
    if raw: return
    station=instance.station if isinstance(instance,StationAssignment) else None
    organization=instance.organization if isinstance(instance,OrganizationMembership) else station.organization
    emit('access.grant_changed','success',station=station,organization=organization,
         resource_type=sender.__name__,resource_id=instance.pk,
         metadata={'subject_user_id':instance.user_id,'role':instance.role,'active':instance.active,'created':created})


@receiver(post_delete, sender=OrganizationMembership)
@receiver(post_delete, sender=StationAssignment)
def grant_deleted(sender, instance, **kwargs):
    station=instance.station if isinstance(instance,StationAssignment) else None
    organization=instance.organization if isinstance(instance,OrganizationMembership) else station.organization
    emit('access.grant_deleted','success',station=station,organization=organization,
         resource_type=sender.__name__,resource_id=instance.pk,metadata={'subject_user_id':instance.user_id})
