from django.conf import settings
from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q


class PhysicalCalculation(models.Model):
    """Immutable calculation payload; only current/invalidation metadata may change."""
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    revision = models.ForeignKey('daily_ops.StageRevision', on_delete=models.PROTECT, related_name='physical_calculations')
    trading_date = models.DateField()
    calculated_at = models.DateTimeField(auto_now_add=True)
    calculated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    current = models.BooleanField(default=True)
    invalidated_at = models.DateTimeField(null=True)
    invalidation_reason = models.TextField(blank=True)
    status = models.CharField(max_length=16)
    payload = models.JSONField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['station', 'trading_date'], condition=Q(current=True), name='unique_current_physical_day')]


class TankCapacityAttestation(models.Model):
    tank = models.ForeignKey('daily_ops.Tank', on_delete=models.PROTECT, related_name='capacity_attestations')
    trading_date = models.DateField()
    capacity = models.DecimalField(max_digits=14, decimal_places=2)
    legacy_invalid_capacity = models.BooleanField(default=False, editable=False)
    reason = models.TextField()
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)
    supersedes = models.ForeignKey('self', null=True, on_delete=models.PROTECT)

    def save(self, *args, **kwargs):
        value = Decimal(str(self.capacity))
        if not value.is_finite() or value <= 0:
            raise ValidationError({'capacity': 'Capacity must be finite and greater than zero.'})
        return super().save(*args, **kwargs)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(capacity__gte=0), name='tank_attested_capacity_nonnegative'), models.CheckConstraint(condition=Q(capacity__gt=0) | Q(capacity=0, legacy_invalid_capacity=True), name='attested_capacity_positive_or_legacy')]


class TankThresholdAttestation(models.Model):
    tank = models.ForeignKey('daily_ops.Tank', on_delete=models.PROTECT, related_name='threshold_attestations')
    trading_date = models.DateField()
    threshold = models.DecimalField(max_digits=14, decimal_places=2)
    reason = models.TextField()
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)
    supersedes = models.ForeignKey('self', null=True, on_delete=models.PROTECT)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(threshold__gte=0), name='tank_attested_threshold_nonnegative')]
