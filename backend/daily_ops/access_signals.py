"""Invalidate session hashes when access grants or permission groups change."""
from django.contrib.auth.models import Group, Permission
from django.db.models import F, Q
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver
from .models import Organization, OrganizationMembership, Station, StationAssignment, User


def bump(queryset, cached_user=None):
    queryset.update(access_version=F('access_version') + 1)
    if cached_user is not None and cached_user.pk:
        cached_user.refresh_from_db(fields=['access_version'])


@receiver([post_save,post_delete], sender=OrganizationMembership)
@receiver([post_save,post_delete], sender=StationAssignment)
def grant_changed(sender, instance, raw=False, **kwargs):
    if raw: return
    cached = instance._state.fields_cache.get('user')
    bump(User.objects.filter(pk=instance.user_id), cached)


@receiver(pre_save, sender=Organization)
def remember_organization(sender, instance, **kwargs):
    instance._previous_active = Organization.objects.filter(pk=instance.pk).values_list('active',flat=True).first() if instance.pk else None


@receiver(post_save, sender=Organization)
def organization_changed(sender, instance, created, raw=False, **kwargs):
    if not raw and not created and instance._previous_active != instance.active:
        bump(User.objects.filter(organization_memberships__organization=instance).distinct())


@receiver(pre_save, sender=Station)
def remember_station(sender, instance, **kwargs):
    instance._previous_organization = Station.objects.filter(pk=instance.pk).values_list('organization_id',flat=True).first() if instance.pk else None


@receiver(post_save, sender=Station)
def station_organization_changed(sender, instance, created, raw=False, **kwargs):
    if not raw and not created and instance._previous_organization != instance.organization_id:
        bump(User.objects.filter(Q(station=instance) | Q(station_assignments__station=instance)).distinct())


@receiver(m2m_changed, sender=User.groups.through)
@receiver(m2m_changed, sender=User.user_permissions.through)
def user_permissions_changed(sender, instance, action, reverse, pk_set, **kwargs):
    if action == 'pre_clear' and reverse:
        relation = instance.user_set
        instance._revoked_user_ids = list(relation.values_list('pk', flat=True))
    if action not in ('post_add','post_remove','post_clear'): return
    if reverse:
        ids = getattr(instance, '_revoked_user_ids', []) if action == 'post_clear' else (pk_set or [])
        users=User.objects.filter(pk__in=ids)
        bump(users)
    else:
        users=User.objects.filter(pk=instance.pk)
        bump(users, instance)
    from .services.security_audit import emit
    for subject in users.select_related('station__organization'):
        emit('access.permission_changed','success',station=subject.station,resource_type='user',resource_id=subject.pk,
             metadata={'subject_user_id':subject.pk,'operation':action,'source':'group_membership' if sender == User.groups.through else 'direct_permission'})


@receiver(m2m_changed, sender=Group.permissions.through)
def group_permissions_changed(sender, instance, action, reverse, pk_set, **kwargs):
    if action == 'pre_clear' and reverse:
        instance._revoked_group_ids = list(instance.group_set.values_list('pk', flat=True))
    if action not in ('post_add','post_remove','post_clear'): return
    group_ids = (getattr(instance, '_revoked_group_ids', []) if action == 'post_clear' else (pk_set or [])) if reverse else [instance.pk]
    users=User.objects.filter(groups__id__in=group_ids).distinct()
    bump(users)
    from .services.security_audit import emit
    for subject in users.select_related('station__organization'):
        emit('access.permission_changed','success',station=subject.station,resource_type='user',resource_id=subject.pk,
             metadata={'subject_user_id':subject.pk,'operation':action,'source':'group_permission'})


@receiver(pre_delete, sender=Permission)
def permission_deleted(sender, instance, **kwargs):
    bump(User.objects.filter(Q(user_permissions=instance) | Q(groups__permissions=instance)).distinct())


@receiver(pre_delete, sender=Group)
def group_deleted(sender, instance, **kwargs):
    users = User.objects.filter(groups=instance)
    bump(users)
    from .services.security_audit import emit
    for subject in users.select_related('station__organization'):
        emit('access.permission_changed', 'success', station=subject.station,
             resource_type='user', resource_id=subject.pk,
             metadata={'subject_user_id': subject.pk, 'operation': 'group_deleted'})
