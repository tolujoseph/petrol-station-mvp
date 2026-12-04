"""Explicit organisation and station grants; legacy stations remain unassigned."""
from django.conf import settings
from django.db import models


class Organization(models.Model):
    name = models.CharField(max_length=150)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)


class OrganizationMembership(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name='memberships')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='organization_memberships')
    role = models.CharField(max_length=20)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['organization','user'], name='unique_organization_member')]


class StationAssignment(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT, related_name='assignments')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='station_assignments')
    role = models.CharField(max_length=20)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['station','user'], name='unique_station_assignment')]


class AccessAdministrationEvent(models.Model):
    """Append-only business record for explicit tenancy administration."""
    actor = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name='access_administration_events')
    organization = models.ForeignKey(Organization,on_delete=models.PROTECT)
    station = models.ForeignKey('daily_ops.Station',on_delete=models.PROTECT,null=True)
    subject = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,null=True,related_name='access_changes_received')
    action = models.CharField(max_length=32)
    reason = models.TextField()
    request_key = models.UUIDField(unique=True)
    fingerprint = models.CharField(max_length=64)
    recorded_at = models.DateTimeField(auto_now_add=True)
    details = models.JSONField(default=dict)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise TypeError('Access administration events are append-only.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise TypeError('Access administration events are append-only.')
