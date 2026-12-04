from django.conf import settings
from django.db import models


class RecalculationObligation(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    trading_date = models.DateField()
    stage = models.CharField(max_length=16)
    status = models.CharField(max_length=16, default='pending')
    reason = models.TextField(blank=True)
    result_id = models.BigIntegerField(null=True)
    attempts = models.PositiveIntegerField(default=0)
    last_actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['station', 'trading_date', 'stage'], name='unique_recalculation_obligation')]
