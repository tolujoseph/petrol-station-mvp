"""Retryable email delivery; duplicate delivery remains possible across crashes."""
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone
from ..models import NotificationOutbox, Station


@transaction.atomic
def deliver_one(outbox_id):
    station_id = NotificationOutbox.objects.values_list('alert__station_id', flat=True).get(pk=outbox_id)
    station = Station.objects.select_for_update(no_key=True).get(pk=station_id)
    item=NotificationOutbox.objects.select_for_update(of=('self',)).select_related('alert__station__organization','recipient').get(pk=outbox_id)
    if item.status not in ('pending','failed'):
        return item.status
    organization = item.alert.station.organization
    if (station.operational_cutover or (organization is not None and not organization.active)
            or not item.recipient.active or item.recipient.station_id != item.alert.station_id
            or not item.alert.active or item.alert.generation != item.generation):
        item.status='cancelled'; item.last_error='Recipient or alert is no longer eligible for delivery.'
        item.save(update_fields=['status','last_error'])
        return item.status
    item.attempts+=1; item.attempted_at=timezone.now()
    try:
        count=send_mail('Station alert requires review',
                        f'A station alert ({item.alert.kind}) requires review for {item.alert.trading_date}. Open the station application for details.',
                        getattr(settings,'DEFAULT_FROM_EMAIL',None),[item.recipient.email],fail_silently=False)
        if count != 1: raise RuntimeError('Mail backend did not accept the notification.')
    except Exception:
        item.status='failed'; item.last_error='Email delivery failed; retry is required.'
    else:
        item.status='sent'; item.last_error=''; item.sent_at=timezone.now()
    item.save(update_fields=['attempts','attempted_at','status','last_error','sent_at'])
    return item.status
