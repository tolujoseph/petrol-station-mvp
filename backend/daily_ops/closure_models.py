"""Audited station accounting-month closure events."""
from django.conf import settings
from django.db import models


class AccountingMonthEvent(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    month = models.DateField()
    action = models.CharField(max_length=8, choices=[('close', 'Close'), ('reopen', 'Reopen')])
    reason = models.TextField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)
    request_key = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    conditions = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['station', 'request_key'], name='unique_month_event_key')]
        indexes = [models.Index(fields=['station', 'month', '-id'], name='month_event_latest_idx')]
