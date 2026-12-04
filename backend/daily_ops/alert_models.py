"""Station-scoped detected conditions, review history and notification outbox."""
from django.conf import settings
from django.db import models


class OperationalAlert(models.Model):
    station = models.ForeignKey('daily_ops.Station', on_delete=models.PROTECT)
    trading_date = models.DateField()
    kind = models.CharField(max_length=48)
    subject = models.CharField(max_length=100, blank=True)
    details = models.JSONField(default=dict)
    active = models.BooleanField(default=True)
    generation = models.PositiveIntegerField(default=1)
    review_status = models.CharField(max_length=16, default='unreviewed')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['station','trading_date','kind','subject'],name='unique_station_detected_alert')]
        indexes = [models.Index(fields=['station','active','trading_date'],name='station_active_alert_idx')]


class AlertReview(models.Model):
    alert = models.ForeignKey(OperationalAlert,on_delete=models.PROTECT,related_name='reviews')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    action = models.CharField(max_length=16)
    reason = models.TextField()
    request_key = models.UUIDField()
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['alert','request_key'],name='unique_alert_review_key')]


class NotificationRecipient(models.Model):
    station = models.ForeignKey('daily_ops.Station',on_delete=models.PROTECT)
    email = models.EmailField()
    active = models.BooleanField(default=True)
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    changed_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['station','email'],name='unique_station_notification_recipient')]


class NotificationOutbox(models.Model):
    alert = models.ForeignKey(OperationalAlert,on_delete=models.PROTECT,related_name='notifications')
    recipient = models.ForeignKey(NotificationRecipient,on_delete=models.PROTECT)
    generation = models.PositiveIntegerField()
    status = models.CharField(max_length=16,default='pending')
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    attempted_at = models.DateTimeField(null=True)
    sent_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['alert','recipient','generation'],name='unique_alert_notification_generation')]
        indexes = [models.Index(fields=['status','id'],name='notification_pending_idx')]


class NotificationRecipientChange(models.Model):
    recipient = models.ForeignKey(NotificationRecipient,on_delete=models.PROTECT,related_name='changes')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT)
    active = models.BooleanField()
    reason = models.TextField()
    recorded_at = models.DateTimeField(auto_now_add=True)
