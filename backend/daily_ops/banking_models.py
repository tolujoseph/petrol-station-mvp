"""Immutable bank deposit facts; allocations belong to a single deposit version."""
from django.conf import settings
from django.db import models
from django.db.models import Q


class BankDeposit(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    key = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    deposit_date = models.DateField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    bank_account = models.CharField(max_length=200, blank=True)
    reference = models.CharField(max_length=200, blank=True)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    supersedes = models.OneToOneField('self', null=True, on_delete=models.PROTECT, related_name='correction')
    proposed_replacement_for = models.ForeignKey('self', null=True, on_delete=models.PROTECT, related_name='replacement_proposals')
    published_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name='+')
    published_at = models.DateTimeField(null=True)
    reason = models.TextField(blank=True)
    voided = models.BooleanField(default=False)
    current = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['station', 'key'], name='unique_station_bank_deposit_key'),
            models.UniqueConstraint(fields=['station', 'bank_account', 'reference'], condition=Q(current=True) & ~Q(reference=''), name='unique_current_bank_reference'),
            models.CheckConstraint(condition=Q(amount__gt=0), name='bank_deposit_positive_amount'),
        ]


class BankAllocation(models.Model):
    deposit = models.ForeignKey(BankDeposit, on_delete=models.PROTECT, related_name='allocations')
    trading_date = models.DateField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    product_type = models.CharField(max_length=20, blank=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(amount__gt=0), name='bank_allocation_positive_amount')]


class BankingCalendar(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    effective_from = models.DateField()
    working_weekdays = models.JSONField()
    excluded_dates = models.JSONField(default=list)
    reason = models.TextField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)


class BankVerification(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    trading_date = models.DateField()
    fingerprint = models.CharField(max_length=64)
    observation = models.JSONField()
    reason = models.TextField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['station', 'trading_date', 'fingerprint', 'actor'], name='unique_bank_verification_observation')]


class BankReconciliationResult(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    trading_date = models.DateField()
    fingerprint = models.CharField(max_length=64)
    payload = models.JSONField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    calculated_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['station', 'trading_date', 'fingerprint'], name='unique_banking_result_inputs')]


class BankDepositEvidence(models.Model):
    deposit = models.ForeignKey(BankDeposit, on_delete=models.PROTECT, related_name='evidence')
    file = models.FileField(upload_to='bank_evidence/')
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    request_key = models.UUIDField()
    sha256 = models.CharField(max_length=64)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['deposit', 'request_key'], name='unique_bank_evidence_key')]


class BankEvidenceRecovery(models.Model):
    evidence = models.ForeignKey(BankDepositEvidence, on_delete=models.PROTECT, related_name='recoveries')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)
    action = models.CharField(max_length=24)
    storage_name = models.CharField(max_length=500, blank=True)
