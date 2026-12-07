"""Application append-only security events, separate from business audit facts."""
import uuid
from django.conf import settings
from django.db import models


class AppendOnlyQuerySet(models.QuerySet):
    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False,
                    update_conflicts=False, update_fields=None, unique_fields=None):
        if update_conflicts:
            raise TypeError('Security events are append-only.')
        return super().bulk_create(objs, batch_size=batch_size,
                                   ignore_conflicts=ignore_conflicts)

    def update(self, **kwargs):
        raise TypeError('Security events are append-only.')
    def delete(self):
        raise TypeError('Security events are append-only.')
    def bulk_update(self, objs, fields, batch_size=None):
        raise TypeError('Security events are append-only.')


class SecurityEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recorded_at = models.DateTimeField(auto_now_add=True, db_index=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name='security_events')
    actor_role = models.CharField(max_length=20, blank=True)
    organization = models.ForeignKey('daily_ops.Organization', null=True, on_delete=models.PROTECT)
    station = models.ForeignKey('daily_ops.Station', null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=80, db_index=True)
    resource_type = models.CharField(max_length=100, blank=True)
    resource_id = models.CharField(max_length=100, blank=True)
    source_ip = models.GenericIPAddressField(null=True)
    user_agent = models.CharField(max_length=300, blank=True)
    request_id = models.UUIDField(null=True, db_index=True)
    outcome = models.CharField(max_length=24)
    reason = models.CharField(max_length=250, blank=True)
    http_status = models.PositiveSmallIntegerField(null=True)
    metadata = models.JSONField(default=dict)
    objects = AppendOnlyQuerySet.as_manager()

    class Meta:
        indexes = [models.Index(fields=['station','-recorded_at'],name='security_station_time_idx'),
                   models.Index(fields=['action','source_ip','-recorded_at'],name='security_action_ip_idx')]

    def save(self, *, force_insert=False, force_update=False, using=None, update_fields=None):
        if not self._state.adding or force_update or update_fields is not None:
            raise TypeError('Security events are append-only.')
        return super().save(force_insert=True, using=using)

    def delete(self, *args, **kwargs):
        raise TypeError('Security events are append-only.')
