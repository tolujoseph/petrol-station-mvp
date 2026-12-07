"""Keep notifications retryable until an operator configures a real mail service."""
from django.core.exceptions import ImproperlyConfigured
from django.core.mail.backends.base import BaseEmailBackend


class UnconfiguredEmailBackend(BaseEmailBackend):
    def send_messages(self, email_messages):
        raise ImproperlyConfigured('Configure DJANGO_SMTP_HOST before sending notifications.')
