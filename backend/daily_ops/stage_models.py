"""Additive storage for the two independently revised submission stages.

Legacy DailyEntry records intentionally remain separate: their combined facts
cannot be safely attributed to fabricated operational/financial revisions.
"""
import uuid
from django.conf import settings
from django.db import models
from django.db.models import Q, Value

RESULTS_KEPT_SEPARATELY = 'Results are recorded with the physical and financial calculations for this date.'
PROCESSING_FAILED = 'Downstream processing failed; facts were saved and require review.'


class TradingDay(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT, related_name='trading_days')
    trading_date = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['station', 'trading_date'], name='unique_station_trading_day')]


class StageRevision(models.Model):
    class Stage(models.TextChoices):
        OPERATIONAL = 'operational', 'Operational'
        FINANCIAL = 'financial', 'Financial'

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        SUBMITTED = 'submitted', 'Submitted'
        PROPOSED = 'proposed', 'Awaiting owner review'

    day = models.ForeignKey(TradingDay, on_delete=models.PROTECT, related_name='revisions')
    stage = models.CharField(max_length=16, choices=Stage.choices)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='stage_revisions_created')
    created_at = models.DateTimeField(auto_now_add=True)
    draft_owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name='owned_stage_drafts')
    legacy_entry = models.ForeignKey('daily_ops.DailyEntry', on_delete=models.PROTECT, null=True, related_name='replacement_stages')
    equipment_resolution = models.ForeignKey('daily_ops.HistoricalEquipmentResolution', on_delete=models.PROTECT, null=True, related_name='stage_revisions')
    needs_equipment_review = models.BooleanField(default=False)
    needs_legacy_review = models.BooleanField(default=False)
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name='stage_revisions_submitted')
    submitted_at = models.DateTimeField(null=True)
    published_at = models.DateTimeField(null=True)
    published_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name='+')
    previous_revision = models.ForeignKey('self', on_delete=models.PROTECT, null=True, related_name='corrections')
    correction_reason = models.TextField(blank=True)
    version = models.PositiveIntegerField(default=1)
    notes = models.TextField(blank=True)
    equipment_snapshot = models.ForeignKey('daily_ops.EquipmentSnapshot', on_delete=models.PROTECT, null=True, related_name='revisions')
    calculation_status = models.CharField(max_length=16, default='unavailable')
    calculation_reason = models.TextField(default=RESULTS_KEPT_SEPARATELY)
    # Database defaults let the previous application version keep inserting rows.
    confirmed_none = models.JSONField(default=list, db_default=Value([], models.JSONField()), blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['day', 'stage'], condition=Q(status='draft'), name='unique_stage_draft'),
            models.CheckConstraint(condition=(Q(status='draft', submitted_at__isnull=True, submitted_by__isnull=True) | Q(status__in=['submitted', 'proposed'], submitted_at__isnull=False, submitted_by__isnull=False)), name='stage_submission_fields_consistent'),
        ]


class StageReading(models.Model):
    revision = models.ForeignKey(StageRevision, on_delete=models.PROTECT, related_name='readings')
    nozzle = models.ForeignKey('daily_ops.Nozzle', on_delete=models.PROTECT, null=True, related_name='stage_readings')
    tank = models.ForeignKey('daily_ops.Tank', on_delete=models.PROTECT, null=True, related_name='stage_readings')
    closing = models.DecimalField(max_digits=14, decimal_places=2)
    closing_revision = models.UUIDField(default=uuid.uuid4, editable=False)
    opening = models.DecimalField(max_digits=14, decimal_places=2, null=True)
    opening_source = models.ForeignKey('self', on_delete=models.PROTECT, null=True, related_name='inherited_by')
    legacy_tank_reading = models.ForeignKey('daily_ops.TankReading', on_delete=models.PROTECT, null=True, related_name='inherited_stage_readings')
    verified_opening = models.ForeignKey('daily_ops.VerifiedOpening', on_delete=models.PROTECT, null=True)
    opening_gap = models.BooleanField(default=False)
    # The manager looked again and says a closing below the opening is what the meter shows.
    lower_confirmed = models.BooleanField(default=False, db_default=False)
    mapping = models.ForeignKey('daily_ops.PumpTankMapping', on_delete=models.PROTECT, null=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=(Q(nozzle__isnull=False, tank__isnull=True) | Q(nozzle__isnull=True, tank__isnull=False)), name='stage_reading_one_equipment'),
            models.CheckConstraint(condition=Q(closing__gte=0) & (Q(opening__isnull=True) | Q(opening__gte=0)), name='stage_reading_nonnegative'),
            models.UniqueConstraint(fields=['revision', 'nozzle'], condition=Q(nozzle__isnull=False), name='stage_unique_nozzle'),
            models.UniqueConstraint(fields=['revision', 'tank'], condition=Q(tank__isnull=False), name='stage_unique_tank'),
        ]


class StageEvidence(models.Model):
    revision = models.ForeignKey(StageRevision, on_delete=models.PROTECT, related_name='evidence')
    reading = models.ForeignKey(StageReading, on_delete=models.PROTECT, null=True, related_name='evidence')
    reading_revision = models.UUIDField(null=True, editable=False)
    reading_closing = models.DecimalField(max_digits=14, decimal_places=2, null=True)
    delivery = models.ForeignKey('daily_ops.StageDelivery', on_delete=models.PROTECT, null=True, related_name='evidence')
    financial_fact = models.ForeignKey('daily_ops.StageFinancialFact', on_delete=models.PROTECT, null=True, related_name='evidence')
    file = models.FileField(upload_to='stage_evidence/')
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    request_key = models.UUIDField()
    sha256 = models.CharField(max_length=64)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['revision', 'request_key'], name='unique_stage_evidence_key')]


class StageDelivery(models.Model):
    revision = models.ForeignKey(StageRevision, on_delete=models.PROTECT, related_name='deliveries')
    tank = models.ForeignKey('daily_ops.Tank', on_delete=models.PROTECT)
    delivery_date = models.DateField()
    purchased = models.DecimalField(max_digits=14, decimal_places=2)
    received = models.DecimalField(max_digits=14, decimal_places=2)
    supplier = models.CharField(max_length=255, blank=True)
    reference = models.CharField(max_length=255, blank=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(purchased__gte=0, received__gte=0), name='stage_delivery_nonnegative')]


class StageMovement(models.Model):
    revision = models.ForeignKey(StageRevision, on_delete=models.PROTECT, related_name='movements')
    tank = models.ForeignKey('daily_ops.Tank', on_delete=models.PROTECT)
    kind = models.CharField(max_length=40)
    quantity = models.DecimalField(max_digits=14, decimal_places=2)
    through_nozzle = models.BooleanField()
    description = models.TextField(blank=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(quantity__gte=0), name='stage_movement_nonnegative')]


class StageFinancialFact(models.Model):
    revision = models.ForeignKey(StageRevision, on_delete=models.PROTECT, related_name='financial_facts')
    source_fact = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='correction_facts')
    lineage_ambiguous = models.BooleanField(default=False, editable=False)
    source_link_untrusted = models.BooleanField(default=False, editable=False)
    financial_effect = models.CharField(max_length=16, choices=[('included', 'Included'), ('excluded', 'Excluded')], default='included', editable=False)
    classification = models.CharField(max_length=40)
    field_version = models.ForeignKey('daily_ops.FinancialFieldVersion', null=True, blank=True, on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    product_type = models.CharField(max_length=10, blank=True)
    product_unknown = models.BooleanField(default=False, db_default=False)
    fact_date = models.DateField(null=True)
    description = models.TextField(blank=True)
    reference = models.CharField(max_length=255, blank=True)
    recipient = models.CharField(max_length=255, blank=True)
    payment_method = models.CharField(max_length=40, blank=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(amount__gte=0), name='stage_financial_nonnegative'),
                       models.CheckConstraint(condition=Q(product_unknown=False) | Q(product_type=''), name='stage_financial_product_or_unknown'),
                       models.UniqueConstraint(fields=['revision', 'source_fact'], condition=Q(source_fact__isnull=False), name='unique_financial_source_per_revision')]


class EquipmentSnapshot(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT, related_name='equipment_snapshots')
    effective_from = models.DateField()
    recorded_at = models.DateTimeField(auto_now_add=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    nozzle_ids = models.JSONField(default=list)
    tank_ids = models.JSONField(default=list)
    tank_capacities = models.JSONField(null=True, default=None)
    tank_thresholds = models.JSONField(null=True, default=None)


class HistoricalEquipmentResolution(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    trading_date = models.DateField()
    nozzle_ids = models.JSONField(default=list)
    tank_ids = models.JSONField(default=list)
    reason = models.TextField()
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)
    supersedes = models.ForeignKey('self', null=True, on_delete=models.PROTECT)


class DraftHandover(models.Model):
    revision = models.ForeignKey(StageRevision, on_delete=models.PROTECT, related_name='handovers')
    from_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='drafts_handed_over')
    to_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='drafts_received')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='draft_handovers_authorized')
    reason = models.TextField()
    recorded_at = models.DateTimeField(auto_now_add=True)
    request_key = models.UUIDField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['revision', 'request_key'], name='unique_draft_handover_key')]


class EvidenceRecovery(models.Model):
    """Append-only audit of recovery and storage issues observed on submission."""
    evidence = models.ForeignKey(StageEvidence, on_delete=models.PROTECT, related_name='recoveries')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)
    action = models.CharField(max_length=24, choices=[
        ('restored', 'Restored'), ('verified_existing', 'Verified existing'),
        ('historical_missing', 'Historical file missing at submission'),
        ('historical_corrupt', 'Historical file corrupt at submission'),
        ('historical_unavailable', 'Historical storage unavailable at submission'),
    ])
    storage_name = models.CharField(max_length=500, blank=True)


class FinancialLineageRecovery(models.Model):
    """Audit an explicitly chosen prior fact, without inferring its identity."""
    revision = models.ForeignKey(StageRevision, on_delete=models.PROTECT, related_name='financial_lineage_recoveries')
    source_fact = models.ForeignKey(StageFinancialFact, on_delete=models.PROTECT, related_name='lineage_recovery_sources')
    fact = models.OneToOneField(StageFinancialFact, on_delete=models.PROTECT, related_name='lineage_recovery')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    recorded_at = models.DateTimeField(auto_now_add=True)
    action = models.CharField(max_length=16, choices=[('restored', 'Restored'), ('linked', 'Linked')])
    reason = models.TextField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['revision', 'source_fact', 'action'], name='unique_financial_lineage_action')]


class DispenserMeasurement(models.Model):
    """An independently measured test run, kept separate from stock reconciliation."""
    nozzle = models.ForeignKey('daily_ops.Nozzle', on_delete=models.PROTECT)
    trading_date = models.DateField()
    indicated_litres = models.DecimalField(max_digits=12, decimal_places=3)
    measured_litres = models.DecimalField(max_digits=12, decimal_places=3)
    reference = models.CharField(max_length=240)
    verified_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    verified_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(indicated_litres__gt=0, measured_litres__gte=0),
                                   name='dispenser_measurement_valid'),
            models.UniqueConstraint(fields=['nozzle', 'trading_date', 'reference'],
                                    name='unique_dispenser_measurement_reference'),
        ]
