from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase
from config.mail import UnconfiguredEmailBackend


class MailConfigurationTests(SimpleTestCase):
    def test_unconfigured_delivery_never_reports_success(self):
        with self.assertRaisesMessage(ImproperlyConfigured, 'DJANGO_SMTP_HOST'):
            UnconfiguredEmailBackend().send_messages([object()])
