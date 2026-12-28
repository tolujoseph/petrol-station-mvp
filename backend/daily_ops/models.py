
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, MaxValueValidator
from django.contrib.auth.models import AbstractUser
from django.db import models, transaction
from django.db.models import Q


class Station(models.Model):
    operational_cutover = models.DateField(null=True, blank=True)
    organization = models.ForeignKey('daily_ops.Organization', on_delete=models.PROTECT, null=True, blank=True, related_name='stations')
    name = models.CharField(max_length=150)
    location = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class User(AbstractUser):
    class Role(models.TextChoices):
        MANAGER = "manager", "Manager"
        OWNER = "owner", "Owner"
        SUPERVISOR = "supervisor", "Supervisor"

    station = models.ForeignKey(
        Station,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="users",
    )
    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.MANAGER,
    )
    access_version = models.PositiveBigIntegerField(default=0)

    def save(self, *args, **kwargs):
        access_fields = {'role', 'station_id', 'password', 'is_active', 'is_staff', 'is_superuser'}
        update_fields = kwargs.get('update_fields')
        written_fields = access_fields if update_fields is None else access_fields.intersection(
            'station_id' if field == 'station' else field for field in update_fields
        )
        if self._state.adding or not written_fields:
            return super().save(*args, **kwargs)
        using = kwargs.get('using') or self._state.db or 'default'
        with transaction.atomic(using=using):
            # Serialize account updates without blocking foreign-key validation
            # for concurrent audit records referencing this account.
            previous = type(self).objects.using(using).select_for_update(no_key=True).get(pk=self.pk)
            changed = any(getattr(self, field) != getattr(previous, field) for field in written_fields)
            self.access_version = previous.access_version + int(changed)
            if update_fields is not None:
                kwargs['update_fields'] = set(update_fields) | {'access_version'}
            return super().save(*args, **kwargs)

    def _get_session_auth_hash(self, secret=None):
        from django.utils.crypto import salted_hmac
        value = '|'.join(str(item) for item in (self.password, self.pk, self.role, self.station_id,
                         self.is_active, self.is_staff, self.is_superuser, self.access_version))
        return salted_hmac('daily_ops.User.session_access', value, secret=secret, algorithm='sha256').hexdigest()

    def __str__(self):
        return self.username


class Pump(models.Model):
    class ProductType(models.TextChoices):
        PMS = "PMS", "PMS"
        AGO = "AGO", "AGO"

    station = models.ForeignKey(
        Station, on_delete=models.CASCADE, related_name="pumps"
    )
    label = models.CharField(max_length=100)
    identifier = models.CharField(max_length=100, null=True, blank=True)
    product_type = models.CharField(max_length=10, choices=ProductType.choices)
    active = models.BooleanField(default=True)
    tank = models.ForeignKey('Tank', null=True, blank=True, on_delete=models.PROTECT, related_name='pumps')

    def clean(self):
        super().clean()
        if self.tank_id and (self.tank.station_id != self.station_id or self.tank.product_type != self.product_type):
            raise ValidationError({'tank': 'Tank must belong to the same station and product.'})

    def save(self, *args, **kwargs):
        self.clean()
        if self.pk:
            old = type(self).objects.get(pk=self.pk)
            if old.station_id != self.station_id or old.product_type != self.product_type or old.label != self.label:
                raise ValidationError('Pump station, product and label cannot be changed.')
            if old.tank_id != self.tank_id and not getattr(self, '_mapping_authorized', False):
                raise ValidationError('Pump mappings must be changed through the equipment service.')
        elif self.tank_id and not getattr(self, '_mapping_authorized', False):
            raise ValidationError('Pump mappings must be created through the equipment service.')
        if self.active and self.tank_id and not self.tank.active:
            raise ValidationError({'tank': 'An active pump requires an active tank.'})
        with transaction.atomic():
            result = super().save(*args, **kwargs)
            if not self.active:
                self.nozzles.update(active=False)
        return result

    class Meta:
        ordering = ["label"]
        constraints = [models.UniqueConstraint(fields=['station', 'identifier'], name='unique_pump_identifier_station')]

    def __str__(self):
        return f"{self.station.name} - {self.label}"


class Tank(models.Model):
    class ProductType(models.TextChoices):
        PMS = "PMS", "PMS"
        AGO = "AGO", "AGO"

    station = models.ForeignKey(
        Station, on_delete=models.CASCADE, related_name="tanks"
    )
    label = models.CharField(max_length=100)
    identifier = models.CharField(max_length=100, null=True, blank=True)
    product_type = models.CharField(max_length=10, choices=ProductType.choices)
    active = models.BooleanField(default=True)
    capacity = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(Decimal('0.01'))])
    low_stock_threshold = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(Decimal('0'))])
    legacy_invalid_capacity = models.BooleanField(default=False, editable=False)

    def clean(self):
        super().clean()
        capacity = Decimal(str(self.capacity)) if self.capacity is not None else None
        threshold = Decimal(str(self.low_stock_threshold)) if self.low_stock_threshold is not None else None
        if capacity is not None and (not capacity.is_finite() or capacity <= 0):
            raise ValidationError({'capacity': 'Capacity must be finite and greater than zero.'})
        if threshold is not None and (not threshold.is_finite() or threshold < 0):
            raise ValidationError({'low_stock_threshold': 'Threshold must be finite and nonnegative.'})
        if capacity is not None and threshold is not None and threshold > capacity:
            raise ValidationError({'low_stock_threshold': 'Threshold cannot exceed capacity.'})

    def save(self, *args, **kwargs):
        self.clean()
        if self.legacy_invalid_capacity:
            self.legacy_invalid_capacity = False
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = set(kwargs['update_fields']) | {'legacy_invalid_capacity'}
        if self.pk:
            old = type(self).objects.get(pk=self.pk)
            if old.station_id != self.station_id or old.product_type != self.product_type or old.label != self.label:
                raise ValidationError('Tank station, product and label cannot be changed.')
        with transaction.atomic():
            result = super().save(*args, **kwargs)
            if not self.active:
                Nozzle.objects.filter(pump__tank=self).update(active=False)
                self.pumps.update(active=False)
        return result

    class Meta:
        ordering = ["label"]
        constraints = [models.UniqueConstraint(fields=['station', 'identifier'], name='unique_tank_identifier_station'), models.CheckConstraint(condition=(Q(capacity__isnull=True) | Q(capacity__gte=0)) & (Q(low_stock_threshold__isnull=True) | Q(low_stock_threshold__gte=0)) & (Q(capacity__isnull=True) | Q(low_stock_threshold__isnull=True) | Q(low_stock_threshold__lte=models.F('capacity'))), name='tank_valid_capacity_threshold'), models.CheckConstraint(condition=Q(capacity__isnull=True) | Q(capacity__gt=0) | Q(capacity=0, legacy_invalid_capacity=True), name='tank_capacity_positive_or_legacy')]

    def __str__(self):
        return f"{self.station.name} - {self.label}"


class Nozzle(models.Model):
    pump = models.ForeignKey(Pump, on_delete=models.PROTECT, related_name='nozzles')
    label = models.CharField(max_length=100)
    active = models.BooleanField(default=True)

    def save(self, *args, **kwargs):
        if self.active and not self.pump.active:
            raise ValidationError({'pump': 'An active nozzle requires an active pump.'})
        if self.pk:
            old = type(self).objects.get(pk=self.pk)
            if old.pump_id != self.pump_id or old.label != self.label:
                raise ValidationError('Nozzle pump and label cannot be changed.')
        return super().save(*args, **kwargs)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['pump', 'label'], name='unique_nozzle_label_per_pump')]


class PumpTankMapping(models.Model):
    pump = models.ForeignKey(Pump, on_delete=models.PROTECT, related_name='mapping_history')
    tank = models.ForeignKey(Tank, on_delete=models.PROTECT, related_name='mapping_history')
    effective_from = models.DateField()
    recorded_at = models.DateTimeField(auto_now_add=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    is_current = models.BooleanField(default=True)
    reason = models.TextField(blank=True)
    supersedes = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='revisions')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['pump', 'effective_from'], condition=Q(is_current=True), name='unique_current_pump_mapping_date')]


class VerifiedOpening(models.Model):
    tank = models.ForeignKey(Tank, null=True, blank=True, on_delete=models.PROTECT, related_name='verified_openings')
    nozzle = models.ForeignKey(Nozzle, null=True, blank=True, on_delete=models.PROTECT, related_name='verified_openings')
    trading_date = models.DateField()
    reading = models.DecimalField(max_digits=14, decimal_places=2, validators=[MinValueValidator(Decimal('0'))])
    verified_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    verified_at = models.DateTimeField(auto_now_add=True)
    reason = models.TextField(blank=True)
    # Starts a new meter: this reading outranks the previous closing on its date.
    meter_replaced = models.BooleanField(default=False, db_default=False)
    # A withdrawn replacement stays in the history but opens nothing.
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    withdrawn_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='withdrawn_openings')
    withdrawal_reason = models.TextField(blank=True, default='', db_default='')

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(meter_replaced=False) | (Q(nozzle__isnull=False) & ~Q(reason='')), name='opening_replaced_meter_reasoned'),
            models.CheckConstraint(condition=Q(withdrawn_at__isnull=True, withdrawn_by__isnull=True, withdrawal_reason='') | (
                Q(meter_replaced=True, withdrawn_at__isnull=False, withdrawn_by__isnull=False) & ~Q(withdrawal_reason='')), name='opening_withdrawal_reasoned'),
            models.CheckConstraint(condition=(Q(tank__isnull=False, nozzle__isnull=True) | Q(tank__isnull=True, nozzle__isnull=False)), name='opening_exactly_one_equipment'),
            models.CheckConstraint(condition=Q(reading__gte=0), name='opening_nonnegative'),
        ]


class ProductPrice(models.Model):
    class Kind(models.TextChoices):
        SELLING = 'selling', 'Selling price'
        LANDING = 'landing', 'Landing cost'

    station = models.ForeignKey(Station, on_delete=models.PROTECT, related_name='prices')
    product_type = models.CharField(max_length=10, choices=Pump.ProductType.choices)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    amount = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal('0'))])
    effective_from = models.DateField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_current = models.BooleanField(default=True)
    supersedes = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='revisions')
    reason = models.TextField(blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['station', 'product_type', 'kind', 'effective_from'], condition=Q(is_current=True), name='unique_current_price_effective_date'), models.CheckConstraint(condition=Q(amount__gte=0), name='price_nonnegative')]


class ProductReconciliationSettings(models.Model):
    station = models.ForeignKey(Station, on_delete=models.PROTECT, related_name='product_reconciliation_settings')
    product_type = models.CharField(max_length=10, choices=Pump.ProductType.choices)
    effective_from = models.DateField()
    calibration_rate = models.DecimalField(max_digits=7, decimal_places=6, default=Decimal('0.0425'), validators=[MinValueValidator(Decimal('0')), MaxValueValidator(Decimal('1'))])
    calibration_tolerance = models.DecimalField(max_digits=7, decimal_places=6, default=Decimal('0.0005'), validators=[MinValueValidator(Decimal('0')), MaxValueValidator(Decimal('1'))])
    physical_tolerance = models.DecimalField(max_digits=12, decimal_places=4, default=Decimal('1'), validators=[MinValueValidator(Decimal('0'))])
    financial_tolerance = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('1000'), validators=[MinValueValidator(Decimal('0'))])
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['station', 'product_type', 'effective_from'], name='unique_product_reconciliation_date'), models.CheckConstraint(condition=Q(calibration_rate__gte=0, calibration_rate__lte=1, calibration_tolerance__gte=0, calibration_tolerance__lte=1, physical_tolerance__gte=0, financial_tolerance__gte=0), name='product_reconciliation_valid_values')]


class DailyEntry(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SUBMITTED = "submitted", "Submitted"

    class CalculationStatus(models.TextChoices):
        PENDING = 'pending', 'Pending'
        AVAILABLE = 'available', 'Available'
        UNAVAILABLE = 'unavailable', 'Unavailable'

    station = models.ForeignKey(
        Station, on_delete=models.CASCADE, related_name="daily_entries"
    )
    manager = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="daily_entries",
    )
    entry_date = models.DateField()
    idempotency_key = models.UUIDField(null=True, blank=True, editable=False)
    request_fingerprint = models.CharField(max_length=64, null=True, blank=True, editable=False)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.DRAFT
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    calculation_status = models.CharField(max_length=20, choices=CalculationStatus.choices, default=CalculationStatus.PENDING)
    calculation_reason = models.TextField(blank=True)
    notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["station", "idempotency_key"],
                condition=Q(idempotency_key__isnull=False),
                name="unique_station_entry_idempotency_key",
            ),
        ]

    def __str__(self):
        return f"{self.station.name} - {self.entry_date} - {self.pk}"


class PumpReading(models.Model):
    daily_entry = models.ForeignKey(
        DailyEntry, on_delete=models.CASCADE, related_name="pump_readings"
    )
    pump = models.ForeignKey(
        Pump, on_delete=models.PROTECT, related_name="readings"
    )
    closing_reading = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["daily_entry", "pump"],
                name="unique_pump_per_daily_entry",
            ),
        ]

    def __str__(self):
        return f"{self.pump.label}: {self.closing_reading}"


class TankReading(models.Model):
    daily_entry = models.ForeignKey(
        DailyEntry, on_delete=models.CASCADE, related_name="tank_readings"
    )
    tank = models.ForeignKey(
        Tank, on_delete=models.PROTECT, related_name="readings"
    )
    closing_reading = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["daily_entry", "tank"],
                name="unique_tank_per_daily_entry",
            ),
        ]

    def __str__(self):
        return f"{self.tank.label}: {self.closing_reading}"


class PumpReadingEvidence(models.Model):
    pump_reading = models.ForeignKey(
        PumpReading, on_delete=models.CASCADE, related_name="evidence_photos"
    )
    image = models.ImageField(upload_to="reading_evidence/pumps/")
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="uploaded_pump_evidence",
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)


class TankReadingEvidence(models.Model):
    tank_reading = models.ForeignKey(
        TankReading, on_delete=models.CASCADE, related_name="evidence_photos"
    )
    image = models.ImageField(upload_to="reading_evidence/tanks/")
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="uploaded_tank_evidence",
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)


class FuelDelivery(models.Model):
    tank = models.ForeignKey(
        Tank, on_delete=models.PROTECT, related_name="deliveries"
    )
    delivery_date = models.DateField()
    quantity = models.DecimalField(max_digits=12, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.tank.label} - {self.quantity}"


class FinancialTransaction(models.Model):
    class ProductType(models.TextChoices):
        PMS = "PMS", "PMS"
        AGO = "AGO", "AGO"

    class TransactionType(models.TextChoices):
        POS = "POS", "POS"
        CASH_BANK = "cash_bank", "Cash / Bank"
        CREDIT = "CREDIT", "Credit"
        EXPENSE = "expense", "Expense"
        TRANSFER = "transfer", "Transfer"
        SHELL_DEPOSIT = "shell_deposit", "Shell Deposit"

    daily_entry = models.ForeignKey(
        DailyEntry,
        on_delete=models.CASCADE,
        related_name="financial_transactions",
    )
    product_type = models.CharField(
        max_length=10, choices=ProductType.choices, blank=True
    )
    transaction_type = models.CharField(
        max_length=30, choices=TransactionType.choices
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    description = models.CharField(max_length=255, blank=True)

    def __str__(self):
        return f"{self.transaction_type}: {self.amount}"


class ProductSettings(models.Model):
    class ProductType(models.TextChoices):
        PMS = "PMS", "PMS"
        AGO = "AGO", "AGO"

    station = models.ForeignKey(
        Station, on_delete=models.CASCADE, related_name="product_settings"
    )
    product_type = models.CharField(max_length=10, choices=ProductType.choices)
    selling_price = models.DecimalField(max_digits=12, decimal_places=2)
    landing_cost = models.DecimalField(max_digits=12, decimal_places=2)
    effective_from = models.DateField()

    class Meta:
        ordering = ["-effective_from"]
        constraints = [
            models.UniqueConstraint(
                fields=["station", "product_type", "effective_from"],
                name="unique_product_settings_effective_date",
            ),
        ]


class ReconciliationSettings(models.Model):
    station = models.ForeignKey(
        Station, on_delete=models.CASCADE, related_name="reconciliation_settings"
    )
    adjustment_divisor = models.DecimalField(
        max_digits=12, decimal_places=4, default=20
    )
    adjustment_factor = models.DecimalField(
        max_digits=12, decimal_places=4, default=0.85
    )
    physical_tolerance = models.DecimalField(
        max_digits=12, decimal_places=4, default=5.00
    )
    # Kept separate from physical reconciliation. Its validation semantics
    # are intentionally not applied until the business rule is confirmed.
    adjustment_tolerance = models.DecimalField(
        max_digits=12, decimal_places=4, default=0.05
    )
    effective_from = models.DateField()

    class Meta:
        ordering = ["-effective_from"]
        constraints = [
            models.UniqueConstraint(
                fields=["station", "effective_from"],
                name="unique_reconciliation_settings_effective_date",
            ),
        ]


class DailyResult(models.Model):
    daily_entry = models.OneToOneField(
        DailyEntry, on_delete=models.CASCADE, related_name="result"
    )
    pump_volume = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tank_movement = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    physical_difference = models.DecimalField(
        max_digits=14, decimal_places=2, default=0
    )
    # Nullable for results calculated before this outcome was persisted.
    physical_within_tolerance = models.BooleanField(null=True, blank=True)
    expected_revenue = models.DecimalField(
        max_digits=14, decimal_places=2, default=0
    )
    actual_sales = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    financial_difference = models.DecimalField(
        max_digits=14, decimal_places=2, default=0
    )
    fuel_cost = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    gross_profit = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    expenses = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    net_profit = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    calculated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Result for entry {self.daily_entry_id}"

from .stage_models import DispenserMeasurement, TradingDay, StageRevision, StageReading, StageEvidence, StageDelivery, StageMovement, StageFinancialFact, EquipmentSnapshot, HistoricalEquipmentResolution, DraftHandover, EvidenceRecovery, FinancialLineageRecovery

from .physical_models import PhysicalCalculation, TankCapacityAttestation, TankThresholdAttestation

from .financial_models import FinancialFieldVersion, FinancialCalculation, FinancialCorrectionReview, FinancialAmbiguityResolution

from .banking_models import BankDeposit, BankAllocation, BankingCalendar, BankVerification, BankReconciliationResult, BankDepositEvidence, BankEvidenceRecovery
from .recalculation_models import RecalculationObligation
from .closure_models import AccountingMonthEvent
from .alert_models import OperationalAlert, AlertReview, NotificationRecipient, NotificationOutbox, NotificationRecipientChange

from .tenancy_models import Organization, OrganizationMembership, StationAssignment, AccessAdministrationEvent
from .security_models import SecurityEvent
from .historical_models import HistoricalAttemptEvent, HistoricalImport, HistoricalWorkbook, HistoricalSourceCell, HistoricalProductVersion
