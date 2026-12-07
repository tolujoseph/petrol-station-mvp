from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import skipUnless
from uuid import uuid4

from django.db import close_old_connections, connection
from django.test import TransactionTestCase
from django.urls import reverse
from rest_framework.test import APIClient

from daily_ops.models import (
    AccessAdministrationEvent, Organization, OrganizationMembership, SecurityEvent,
    Station, StationAssignment, User,
)


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row-lock semantics')
class AccessAdministrationConcurrencyTests(TransactionTestCase):
    def setUp(self):
        org = Organization.objects.create(name='Concurrent business')
        self.station = Station.objects.create(name='Concurrent station', organization=org)
        self.owner = User.objects.create_user('station-owner', password='original-Owner-password',
                                              station=self.station, role='owner')
        OrganizationMembership.objects.create(organization=org, user=self.owner, role='owner')
        self.grant = StationAssignment.objects.create(station=self.station, user=self.owner, role='owner')
        self.owner.refresh_from_db()
        self.password_admin = User.objects.create_superuser('password-admin')
        self.grant_admin = User.objects.create_superuser('grant-admin')
        self.owner_session = APIClient()
        self.owner_session.force_login(self.owner)
        self.assertEqual(self.owner_session.get('/api/station/inventory/').status_code, 200)

    def post(self, actor, path, body, intercept, *, password=False):
        try:
            client = APIClient(raise_request_exception=False)
            client.force_login(actor)
            with connection.execute_wrapper(intercept):
                return client.post(path, body, format='multipart' if password else 'json')
        finally:
            close_old_connections()

    def assert_both_operations_succeed(self, *, password_first):
        first_has_lock = Event()
        second_at_lock = Event()
        new_password = 'new-Owner-password-837294!'
        initial_version = self.owner.access_version

        def account_sql(execute, sql, params, many, context):
            if sql.startswith('SELECT') and '"daily_ops_user"' in sql and 'FOR ' in sql:
                if password_first:
                    result = execute(sql, params, many, context)
                    first_has_lock.set()
                    self.assertTrue(second_at_lock.wait(15))
                    return result
                second_at_lock.set()
            return execute(sql, params, many, context)

        def grant_sql(execute, sql, params, many, context):
            if password_first and sql.startswith('SELECT') and '"daily_ops_user"' in sql and 'FOR ' in sql and self.owner.pk in params:
                second_at_lock.set()
            if not password_first and sql.startswith('UPDATE "daily_ops_stationassignment"'):
                first_has_lock.set()
                self.assertTrue(second_at_lock.wait(15))
            return execute(sql, params, many, context)

        password_path = reverse('admin:auth_user_password_change', args=[self.owner.pk])
        grant_path = f'/api/security/stations/{self.station.id}/access/'
        with ThreadPoolExecutor(max_workers=2) as pool:
            def reset():
                return pool.submit(self.post, self.password_admin, password_path,
                                   {'password1': new_password, 'password2': new_password, 'usable_password': 'true'},
                                   account_sql, password=True)

            def revoke():
                return pool.submit(self.post, self.grant_admin, grant_path,
                                   {'user_id': self.owner.pk, 'action': 'revoke', 'reason': 'Access ended',
                                    'idempotency_key': str(uuid4())}, grant_sql)

            if password_first:
                reset_result = reset()
                self.assertTrue(first_has_lock.wait(15))
                revoke_result = revoke()
            else:
                revoke_result = revoke()
                self.assertTrue(first_has_lock.wait(15))
                reset_result = reset()
            self.assertEqual(reset_result.result(timeout=25).status_code, 302)
            self.assertEqual(revoke_result.result(timeout=25).status_code, 201)

        self.owner.refresh_from_db()
        self.grant.refresh_from_db()
        self.assertTrue(self.owner.check_password(new_password))
        self.assertFalse(self.grant.active)
        self.assertEqual(self.owner.access_version, initial_version + 2)
        self.assertEqual(self.owner_session.get('/api/auth/me/').status_code, 403)
        self.assertTrue(self.owner_session.login(username=self.owner.username, password=new_password))
        self.assertEqual(self.owner_session.get('/api/station/inventory/').status_code, 404)

        password_event = SecurityEvent.objects.get(action='account.access_changed', actor=self.password_admin,
                                                   resource_id=str(self.owner.pk), station=self.station)
        self.assertEqual(password_event.metadata['changes'], {'password_changed': True})
        self.assertEqual(password_event.outcome, 'success')
        revoke_event = SecurityEvent.objects.get(action='access.station_revoke', actor=self.grant_admin,
                                                 resource_id=str(self.owner.pk), station=self.station)
        self.assertEqual(revoke_event.outcome, 'success')
        self.assertFalse(revoke_event.metadata['active'])
        self.assertTrue(SecurityEvent.objects.filter(action='access.grant_changed', actor=self.grant_admin,
                                                     resource_id=str(self.grant.pk), metadata__active=False).exists())
        self.assertEqual(AccessAdministrationEvent.objects.get(action='station.revoke', subject=self.owner).actor,
                         self.grant_admin)

    def test_admin_password_reset_takes_account_lock_first(self):
        self.assert_both_operations_succeed(password_first=True)

    def test_station_revocation_takes_account_lock_first(self):
        self.assert_both_operations_succeed(password_first=False)
