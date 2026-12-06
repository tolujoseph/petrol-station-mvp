from unittest.mock import patch
from django.db import OperationalError
from django.test import TestCase


class HealthTests(TestCase):
    def test_probes_and_database_failure(self):
        self.assertEqual(self.client.get('/health/live/').status_code, 200)
        self.assertEqual(self.client.get('/health/ready/').status_code, 200)
        with patch('config.health.connection.cursor', side_effect=OperationalError('secret database details')):
            response=self.client.get('/health/ready/')
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b'secret', response.content)
        with patch('config.health.default_storage.exists', side_effect=OSError('secret storage details')):
            response=self.client.get('/health/ready/')
        self.assertEqual(response.status_code,503)
        self.assertNotIn(b'secret',response.content)

    def test_configured_storage_sentinel_must_exist(self):
        with self.settings(EVIDENCE_HEALTH_OBJECT='_health_probe_/sentinel'):
            response = self.client.get('/health/ready/')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['storage'], 'unavailable')

    def test_internal_probe_host_does_not_relax_application_host_checks(self):
        with self.settings(ALLOWED_HOSTS=['station.example'], SECURE_SSL_REDIRECT=False):
            self.assertEqual(self.client.get('/health/live/', HTTP_HOST='169.254.1.1').status_code, 200)
            self.assertEqual(self.client.post('/health/live/', HTTP_HOST='169.254.1.1').status_code, 405)
            self.assertEqual(self.client.get('/api/auth/csrf/', HTTP_HOST='169.254.1.1').status_code, 400)
