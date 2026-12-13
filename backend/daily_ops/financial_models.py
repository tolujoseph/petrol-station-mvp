import uuid
from django.conf import settings
from django.db import models
from django.db.models import Q


class FinancialFieldVersion(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    key = models.UUIDField(default=uuid.uuid4)
    effective_from = models.DateField(null=True)
    name = models.CharField(max_length=120)
    classification = models.CharField(max_length=40)
    active = models.BooleanField(default=True)
    current = models.BooleanField(default=True)
    supersedes = models.ForeignKey('self', null=True, on_delete=models.PROTECT)
    reason = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['station', 'key', '-effective_from', '-id'], name='financial_field_timeline')]
        constraints = [models.UniqueConstraint(fields=['station', 'key'], condition=Q(current=True), name='unique_current_financial_field')]


class FinancialCalculation(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    trading_date = models.DateField()
    operational_revision = models.ForeignKey('daily_ops.StageRevision', null=True, on_delete=models.PROTECT, related_name='financial_calculations_operational')
    financial_revision = models.ForeignKey('daily_ops.StageRevision', null=True, on_delete=models.PROTECT, related_name='financial_calculations_financial')
    physical_calculation = models.ForeignKey('daily_ops.PhysicalCalculation', null=True, on_delete=models.PROTECT)
    calculated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    calculated_at = models.DateTimeField(auto_now_add=True)
    current = models.BooleanField(default=True)
    invalidated_at = models.DateTimeField(null=True)
    invalidation_reason = models.TextField(blank=True)
    status = models.CharField(max_length=16)
    payload = models.JSONField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['station', 'trading_date'], condition=Q(current=True), name='unique_current_financial_day')]


class FinancialCorrectionReview(models.Model):
    """Audit of a revenue-changing submission; review never gates the submission."""
    revision = models.OneToOneField('daily_ops.StageRevision', on_delete=models.PROTECT, related_name='revenue_review')
    previous_revision = models.ForeignKey('daily_ops.StageRevision', null=True, on_delete=models.PROTECT, related_name='subsequent_revenue_reviews')
    legacy_entry = models.ForeignKey('daily_ops.DailyEntry', null=True, on_delete=models.PROTECT, related_name='revenue_reviews')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='financial_corrections_flagged')
    submitted_at = models.DateTimeField()
    reason = models.TextField()
    impact_known = models.BooleanField(default=True)
    original_sales = models.DecimalField(max_digits=24, decimal_places=2, null=True)
    corrected_sales = models.DecimalField(max_digits=24, decimal_places=2, null=True)
    sales_change = models.DecimalField(max_digits=24, decimal_places=2, null=True)
    original_sales_by_product = models.JSONField(null=True)
    corrected_sales_by_product = models.JSONField(null=True)
    sales_change_by_product = models.JSONField(null=True)
    original_facts = models.JSONField()
    corrected_facts = models.JSONField()
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name='financial_corrections_reviewed')
    reviewed_at = models.DateTimeField(null=True)
    review_note = models.TextField(blank=True)


class FinancialAmbiguityResolution(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    previous_revision = models.ForeignKey('daily_ops.StageRevision', on_delete=models.PROTECT, related_name='ambiguity_resolutions_source')
    revision = models.OneToOneField('daily_ops.StageRevision', on_delete=models.PROTECT, related_name='ambiguity_resolution')
    previous_calculation = models.ForeignKey('daily_ops.FinancialCalculation', null=True, on_delete=models.PROTECT, related_name='prior_ambiguity_resolutions')
    result_calculation = models.ForeignKey('daily_ops.FinancialCalculation', null=True, on_delete=models.PROTECT, related_name='result_ambiguity_resolutions')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    request_key = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    recorded_at = models.DateTimeField(auto_now_add=True)
    decisions = models.JSONField()
    impact_snapshot = models.JSONField(null=True)
    impact_operational_revision = models.ForeignKey('daily_ops.StageRevision', null=True, on_delete=models.PROTECT, related_name='impact_source_resolutions')
    impact_physical_calculation = models.ForeignKey('daily_ops.PhysicalCalculation', null=True, on_delete=models.PROTECT, related_name='impact_source_resolutions')
    impact_recovery_status = models.CharField(max_length=16, default='pending')
    impact_recovery_reason = models.TextField(blank=True)
    impact_recovery_at = models.DateTimeField(null=True)
    impact_recovery_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name='recovered_financial_impacts')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['station', 'request_key'], name='unique_financial_resolution_key')]
