"""Server-side station authorization; no organisation ownership is inferred."""
from django.http import Http404

from ..models import OrganizationMembership, Station, StationAssignment, User


def platform_admin(user):
    return user.is_authenticated and user.is_active and user.is_staff and user.is_superuser


def can_access_station(user, station):
    if not user.is_authenticated or not user.is_active or not station or user.role not in (User.Role.OWNER,User.Role.MANAGER,User.Role.SUPERVISOR):
        return False
    if station.organization_id is None:
        # Legacy stations retain only their existing explicit user.station grant.
        return user.station_id == station.id
    if not station.organization.active:
        return False
    return (OrganizationMembership.objects.filter(organization_id=station.organization_id,user=user,role=user.role,active=True).exists()
            and StationAssignment.objects.filter(station=station,user=user,role=user.role,active=True).exists())

def lock_station_for_actor(station, actor, *, owner_only=False, allow_supervisor=False, publishing=False):
    """Recheck access inside a write transaction, locking station before account.

    `publishing` admits only those who may publish corrections, for the calculation
    that follows a publication.
    """
    locked = Station.objects.select_for_update(no_key=True).get(pk=station.pk)
    current = User.objects.select_for_update(no_key=True).filter(pk=actor.pk).first()
    if (current is None or current.access_version != actor.access_version
            or current.role != actor.role or not can_access_station(current, locked)
            or (owner_only and current.role != User.Role.OWNER)
            or (publishing and not can_publish_corrections(current, locked))
            or (not allow_supervisor and not publishing and current.role == User.Role.SUPERVISOR)):
        raise Http404
    return locked


def can_publish_corrections(actor, station):
    return can_access_station(actor, station) and (actor.role == User.Role.OWNER or platform_admin(actor))
