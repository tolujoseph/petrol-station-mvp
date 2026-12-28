from unittest.mock import patch
from uuid import uuid4
from django.contrib import admin
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient
from daily_ops.services.security_audit import source_ip
from daily_ops.models import BankDeposit, SecurityEvent, Station, User


class SecurityAuditTests(TestCase):
    def setUp(self):
        self.station=Station.objects.create(name='Security station')
        self.owner=User.objects.create_user(username='audit-owner',password='test-password',station=self.station,role='owner')
        self.client=APIClient(); self.client.force_login(self.owner)

    def test_request_events_scope_redaction_proxy_and_append_only(self):
        response=self.client.get('/api/station/inventory/?password=never-log-this&product=PMS',REMOTE_ADDR='203.0.113.42',
                                 HTTP_X_FORWARDED_FOR='198.51.100.9',HTTP_USER_AGENT='browser password=never-log-this')
        self.assertEqual(response.status_code,200)
        event=SecurityEvent.objects.filter(action='request.end',request_id=response['X-Request-ID']).get()
        self.assertEqual(event.actor_id,self.owner.id); self.assertEqual(event.station_id,self.station.id)
        self.assertEqual(event.source_ip,'203.0.113.42'); self.assertEqual(event.user_agent,'[redacted]')
        self.assertNotIn('never-log-this',str(event.metadata)); self.assertEqual(event.metadata['filters']['product'],'PMS')
        with self.assertRaises(TypeError): SecurityEvent.objects.filter(pk=event.pk).update(outcome='changed')
        with self.assertRaises(TypeError): SecurityEvent.objects.filter(pk=event.pk).delete()
        event.reason='changed'
        with self.assertRaises(TypeError): event.save()
        self.assertFalse(admin.site.is_registered(SecurityEvent))
        with override_settings(SECURITY_TRUSTED_PROXIES=['203.0.113.0/24']):
            trusted=self.client.get('/api/station/inventory/',REMOTE_ADDR='203.0.113.42',HTTP_X_FORWARDED_FOR='198.51.100.9, 203.0.113.1')
        self.assertEqual(SecurityEvent.objects.get(action='request.end',request_id=trusted['X-Request-ID']).source_ip,'198.51.100.9')

    def test_scoped_audit_access_and_logging_failure_policy(self):
        other=Station.objects.create(name='Other security station')
        foreign=User.objects.create_user(username='other-audit-owner',station=other,role='owner')
        other_client=APIClient(); other_client.force_login(foreign); other_client.get('/api/station/inventory/')
        results=self.client.get('/api/station/security-events/').data['results']
        self.assertTrue(results); self.assertTrue(all(item['station_id']==self.station.id for item in results))
        self.assertEqual(self.client.get('/api/security/events/').status_code,404)
        platform_user = User.objects.create_superuser(username='audit-platform-admin', password='test-password')
        platform_client = APIClient()
        platform_client.force_login(platform_user)
        self.assertEqual(platform_client.get('/api/security/events/').status_code, 200)
        platform_user.is_staff = False
        platform_user.save(update_fields=['is_staff'])
        platform_client.force_login(platform_user)
        self.assertEqual(platform_client.get('/api/security/events/').status_code, 404)
        self.assertEqual(platform_client.get('/api/security/monitor/').status_code, 404)
        data={'idempotency_key':str(uuid4()),'deposit_date':'2026-01-01','amount':'100'}
        with patch('daily_ops.services.security_audit.SecurityEvent.objects.create',side_effect=RuntimeError('database failure')):
            blocked=self.client.post('/api/station/bank-deposits/',data,format='json')
        self.assertEqual(blocked.status_code,503); self.assertFalse(BankDeposit.objects.exists())
        original=SecurityEvent.objects.create; calls=[]
        def sometimes(**kwargs):
            calls.append(kwargs['action'])
            if kwargs['action']=='request.end': raise RuntimeError('audit unavailable')
            return original(**kwargs)
        with patch('daily_ops.services.security_audit.SecurityEvent.objects.create',side_effect=sometimes):
            saved=self.client.post('/api/station/bank-deposits/',data,format='json')
        self.assertEqual(saved.status_code,201); self.assertEqual(saved['X-Security-Audit'],'incomplete')
        self.assertTrue(BankDeposit.objects.filter(pk=saved.data['id']).exists())
        self.assertTrue(SecurityEvent.objects.filter(action='request.start',request_id=saved['X-Request-ID']).exists())

    @override_settings(SECURITY_LOGIN_ATTEMPT_LIMIT=2)
    def test_failed_login_rate_limit_and_no_password_logging(self):
        client=APIClient()
        for _ in range(2):
            response=client.post('/api-auth/login/',{'username':'audit-owner','password':'bad-secret-password'})
            self.assertEqual(response.status_code,200)
        response=client.post('/api-auth/login/',{'username':'audit-owner','password':'bad-secret-password'})
        self.assertEqual(response.status_code,429)
        self.assertEqual(SecurityEvent.objects.filter(action='authentication.failed').count(),2)
        self.assertNotIn('bad-secret-password',str(list(SecurityEvent.objects.values())))

    @override_settings(SECURITY_EXPORT_LIMIT_PER_HOUR=1)
    def test_export_rate_limit_audit_access_and_logout_events(self):
        url='/api/station/exports/submitted-facts/?start=2026-01-01&end=2026-01-01'
        self.assertEqual(self.client.get(url).status_code,200)
        self.assertEqual(self.client.get(url).status_code,429)
        self.assertTrue(SecurityEvent.objects.filter(action='export.rate_limited',actor=self.owner,station=self.station).exists())
        log=self.client.get('/api/station/security-events/')
        self.assertEqual(log.status_code,200)
        self.assertTrue(SecurityEvent.objects.filter(action='request.end',resource_type='SecurityEventsView',actor=self.owner).exists())
        self.client.logout()
        self.assertTrue(SecurityEvent.objects.filter(action='authentication.logout',actor=self.owner).exists())

    def test_account_access_changes_are_recorded_without_password_hashes(self):
        self.owner.role='manager'; self.owner.set_password('new-password-should-not-appear')
        self.owner.save(update_fields=['role','password'])
        event=SecurityEvent.objects.filter(action='account.access_changed',resource_id=str(self.owner.id)).latest('recorded_at')
        self.assertEqual(event.metadata['changes']['role']['after'],'manager')
        self.assertTrue(event.metadata['changes']['password_changed'])
        self.assertNotIn('new-password-should-not-appear',str(event.metadata))
        self.assertNotIn(self.owner.password,str(event.metadata))

    def test_json_session_login_rotates_csrf_and_logout_requires_it(self):
        client = APIClient(enforce_csrf_checks=True)
        login = '/api/auth/login/'
        credentials = {'username': self.owner.username, 'password': 'test-password'}
        self.assertEqual(client.post(login, credentials, format='json').status_code, 403)
        token = client.get('/api/auth/csrf/').data['csrfToken']
        wrong = client.post(login, {**credentials, 'password': 'incorrect'},
                            format='json', HTTP_X_CSRFTOKEN=token)
        self.assertEqual(wrong.status_code, 401)
        response = client.post(login, credentials, format='json', HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(client.get('/api/auth/me/').data['id'], self.owner.id)
        self.assertEqual(client.post('/api/auth/logout/', HTTP_X_CSRFTOKEN=token).status_code, 403)
        self.assertEqual(client.post('/api/auth/logout/',
                                    HTTP_X_CSRFTOKEN=response.json()['csrfToken']).status_code, 200)
        self.assertEqual(client.get('/api/auth/me/').status_code, 403)

    def test_audit_completion_failure_blocks_sensitive_response(self):
        create = SecurityEvent.objects.create

        def fail_completion(**kwargs):
            if kwargs['action'] == 'request.end':
                raise RuntimeError('audit unavailable')
            return create(**kwargs)

        with patch.object(SecurityEvent.objects, 'create', side_effect=fail_completion):
            response = self.client.get('/api/station/security-events/')
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('results', response.json())
        self.assertEqual(response['X-Security-Audit'], 'incomplete')

    def test_account_reactivation_cannot_restore_a_preexisting_session(self):
        self.owner.is_active = False
        self.owner.save(update_fields=['is_active'])
        self.owner.is_active = True
        self.owner.save(update_fields=['is_active'])
        self.assertEqual(self.client.get('/api/auth/me/').status_code, 403)

    @override_settings(SECURE_SSL_REDIRECT=True,
                       SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
                       SECURITY_TRUSTED_PROXIES=['203.0.113.0/24'])
    def test_forwarded_tls_requires_a_trusted_immediate_peer(self):
        url = '/api/auth/csrf/'
        self.assertEqual(self.client.get(url, REMOTE_ADDR='198.51.100.9',
                                         HTTP_X_FORWARDED_PROTO='https').status_code, 301)
        self.assertEqual(self.client.get(url, REMOTE_ADDR='203.0.113.4',
                                         HTTP_X_FORWARDED_PROTO='https').status_code, 200)
        self.assertEqual(self.client.get(url, REMOTE_ADDR='203.0.113.4',
                                         HTTP_X_FORWARDED_PROTO='https,http').status_code, 301)


class ForwardedAddressTests(SimpleTestCase):
    @override_settings(SECURITY_TRUSTED_PROXIES=['203.0.113.0/24'])
    def test_only_addresses_added_by_our_proxies_are_believed(self):
        ours, other, client = '203.0.113.42', '203.0.113.1', '198.51.100.9'
        for name, remote, header, expected in (
                ('real client', ours, f'{client}, {other}', client), ('invented first entry', ours, f'10.0.0.1, {client}, {other}', client),
                ('garbage left of the client', ours, f'nonsense, {client}', client), ('garbage next to our proxy', ours, f'{client}, nonsense, {other}', other),
                ('only garbage', ours, 'nonsense', ours), ('blank entry', ours, f'{client}, , {other}', other), ('no header', ours, '', ours),
                ('header sent straight to us', client, '10.0.0.1', client)):
            with self.subTest(name):
                self.assertEqual(source_ip(RequestFactory().get('/', REMOTE_ADDR=remote, HTTP_X_FORWARDED_FOR=header)), expected)
