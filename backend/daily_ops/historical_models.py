from django.conf import settings
from django.db import models


class HistoricalImport(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    digest = models.CharField(max_length=64, unique=True)
    start = models.DateField()
    end = models.DateField()
    plan = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)


class HistoricalWorkbook(models.Model):
    batch = models.ForeignKey(HistoricalImport, on_delete=models.PROTECT, related_name='workbooks')
    name = models.CharField(max_length=255)
    sha256 = models.CharField(max_length=64)
    content = models.BinaryField(editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['batch', 'sha256'], name='unique_historical_workbook'),
        ]


class HistoricalSourceCell(models.Model):
    workbook = models.ForeignKey(HistoricalWorkbook, on_delete=models.PROTECT, related_name='cells')
    sheet = models.CharField(max_length=31)
    coordinate = models.CharField(max_length=16)
    business_date = models.DateField(null=True)
    product = models.CharField(max_length=8, blank=True)
    source = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['workbook', 'sheet', 'coordinate'], name='unique_historical_source_cell',
            ),
        ]


class HistoricalProductVersion(models.Model):
    batch = models.ForeignKey(HistoricalImport, on_delete=models.PROTECT, related_name='versions')
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    date = models.DateField()
    product = models.CharField(max_length=8)
    predecessor = models.OneToOneField(
        'self', null=True, on_delete=models.PROTECT, related_name='successor',
    )
    result = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['batch', 'date', 'product'], name='unique_historical_batch_product'),
        ]
        indexes = [models.Index(fields=['station', 'date', 'product'])]


class HistoricalAttemptEvent(models.Model):
    attempt = models.UUIDField(db_index=True)
    station_id = models.PositiveBigIntegerField(null=True)
    operator_id = models.PositiveBigIntegerField(null=True)
    source_digest = models.CharField(max_length=64, blank=True)
    plan_digest = models.CharField(max_length=64, blank=True)
    outcome = models.CharField(max_length=16)
    failure_category = models.CharField(max_length=32, blank=True)
    batch = models.ForeignKey(HistoricalImport, null=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['attempt'], condition=models.Q(outcome='started'),
                                    name='unique_historical_attempt_start'),
            models.UniqueConstraint(fields=['attempt'], condition=~models.Q(outcome='started'),
                                    name='unique_historical_attempt_outcome'),
        ]
