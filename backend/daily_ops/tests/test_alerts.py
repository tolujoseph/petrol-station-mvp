from unittest.mock import patch
from uuid import uuid4
from django.test import TestCase
from django.utils import timezone
from daily_ops.models import NotificationOutbox, OperationalAlert, StageRevision, StageReading, Station, User
from daily_ops.services.alerts import refresh_day_for_system
from daily_ops.services.notification_delivery import deliver_one
from daily_ops.services.physical import calculate_day
from daily_ops.services.stages import invalidate_after_revision
from daily_ops.tests import test_physical


class AlertTests(TestCase):
    setUp=test_physical.PhysicalTests.setUp

    def test_detection_review_delivery_and_scope(self):
        recipient=self.client.post('/api/station/notification-recipients/',{'email':'owner@example.test','active':True,'reason':'Station alerts'},format='json')
        self.assertEqual(recipient.status_code,201,recipient.data)
        calculate_day(self.station,self.day.trading_date,self.user)
        url='/api/station/alerts/'
        request={'start':'2026-01-01','end':'2026-01-01'}
        self.assertEqual(self.client.post(url,request,format='json').status_code,200)
        alert=OperationalAlert.objects.get(station=self.station,kind='raw_physical')
        filtered=self.client.get(url+'?kind=raw_physical&product=PMS')
        self.assertEqual(filtered.data['count'],1)
        self.assertIn('tolerance',filtered.data['results'][0]['details'])
        count=NotificationOutbox.objects.count()
        self.client.post(url,request,format='json')
        self.assertEqual(NotificationOutbox.objects.count(),count)
        outbox=NotificationOutbox.objects.filter(alert=alert).get()
        with patch('daily_ops.services.notification_delivery.send_mail',side_effect=OSError('secret mail error')):
            self.assertEqual(deliver_one(outbox.id),'failed')
        outbox.refresh_from_db(); self.assertNotIn('secret',outbox.last_error); self.assertEqual(outbox.attempts,1)
        with patch('daily_ops.services.notification_delivery.send_mail',return_value=1) as send:
            self.assertEqual(deliver_one(outbox.id),'sent')
            self.assertEqual(deliver_one(outbox.id),'sent'); self.assertEqual(send.call_count,1)
        review={'idempotency_key':str(uuid4()),'action':'acknowledge','reason':'Review underway'}
        endpoint=f'/api/station/alerts/{alert.id}/review/'
        self.assertEqual(self.client.post(endpoint,review,format='json').status_code,201)
        self.assertEqual(self.client.post(endpoint,review,format='json').status_code,200)
        self.assertEqual(self.client.post(endpoint,dict(review,idempotency_key=str(uuid4()),action='resolve'),format='json').status_code,400)
        self.assertTrue(OperationalAlert.objects.get(pk=alert.id).active)
        corrected=StageRevision.objects.create(day=self.day,stage='operational',status='submitted',created_by=self.user,submitted_by=self.user,submitted_at=timezone.now(),previous_revision=self.rev,equipment_snapshot=self.rev.equipment_snapshot,correction_reason='Corrected reading')
        StageReading.objects.create(revision=corrected,nozzle=self.nozzle,opening=0,closing=100,mapping=self.mapping)
        StageReading.objects.create(revision=corrected,tank=self.tank,opening=1000,closing=900)
        invalidate_after_revision(corrected); calculate_day(self.station,self.day.trading_date,self.user); refresh_day_for_system(self.station,self.day.trading_date)
        alert.refresh_from_db(); self.assertFalse(alert.active)
        self.assertEqual(self.client.post(endpoint,dict(review,idempotency_key=str(uuid4()),action='resolve'),format='json').status_code,201)
        self.assertEqual(OperationalAlert.objects.get(pk=alert.id).review_status,'resolved')
        # The old breach returning is a new occurrence and gets one new notice.
        again=StageRevision.objects.create(day=self.day,stage='operational',status='submitted',created_by=self.user,submitted_by=self.user,submitted_at=timezone.now(),previous_revision=corrected,equipment_snapshot=self.rev.equipment_snapshot,correction_reason='New correction')
        StageReading.objects.create(revision=again,nozzle=self.nozzle,opening=0,closing=104.25,mapping=self.mapping)
        StageReading.objects.create(revision=again,tank=self.tank,opening=1000,closing=900)
        invalidate_after_revision(again); calculate_day(self.station,self.day.trading_date,self.user); refresh_day_for_system(self.station,self.day.trading_date)
        alert.refresh_from_db(); self.assertTrue(alert.active); self.assertEqual(alert.generation,2)
        self.assertEqual(alert.review_status,'unreviewed')
        self.assertEqual(NotificationOutbox.objects.filter(alert=alert).count(),2)
        manager=User.objects.create_user(username='alert-manager',station=self.station,role='manager')
        self.client.force_authenticate(manager)
        self.assertEqual(self.client.get(url).status_code,404)
        self.assertEqual(self.client.post(endpoint,review,format='json').status_code,404)
        foreign=Station.objects.create(name='Foreign alert station'); owner=User.objects.create_user(username='foreign-alert',station=foreign,role='owner')
        self.client.force_authenticate(owner)
        self.assertEqual(self.client.get(url).data['count'],0)
        self.assertEqual(self.client.post(endpoint,review,format='json').status_code,404)

    def test_alert_failure_does_not_undo_committed_calculation(self):
        with patch('daily_ops.services.alerts.refresh_day_for_system',side_effect=RuntimeError('alert offline')):
            with self.captureOnCommitCallbacks(execute=True):
                row,_=calculate_day(self.station,self.day.trading_date,self.user)
        self.assertTrue(type(row).objects.filter(pk=row.id,current=True).exists())
