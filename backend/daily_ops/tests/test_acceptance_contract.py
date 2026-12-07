from uuid import uuid4

from django.test import TestCase
from rest_framework.test import APIClient

from daily_ops.models import Organization, OrganizationMembership, Station, StationAssignment, User


class AcceptanceContractTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name='Primary business')
        self.station = Station.objects.create(name='Selected station', organization=self.organization)
        self.primary = Station.objects.create(name='Primary station', organization=self.organization)
        self.foreign = Station.objects.create(name='Foreign station', organization=Organization.objects.create(name='Foreign business'))
        self.owner, _ = self.account('owner', 'owner', self.station, self.station)
        self.client = APIClient()
        self.client.force_authenticate(self.owner)

    def account(self, name, role, primary, assigned, active=True):
        user = User.objects.create_user(username=name, role=role, station=primary, is_active=active)
        OrganizationMembership.objects.create(organization=assigned.organization, user=user, role=role)
        grant = StationAssignment.objects.create(station=assigned, user=user, role=role)
        user.refresh_from_db()
        return user, grant

    def test_handover_checks_current_grant_role_and_account_for_primary_and_secondary(self):
        first, _ = self.account('first', 'manager', self.station, self.station)
        relief, grant = self.account('relief', 'manager', self.primary, self.station)
        inactive, _ = self.account('inactive', 'manager', self.station, self.station, active=False)
        reviewer, _ = self.account('reviewer', 'supervisor', self.station, self.station)
        foreign, _ = self.account('foreign', 'manager', self.foreign, self.foreign)
        draft = self.client.post('/api/trading-days/2026-01-02/financial/draft/', {}, format='json').data
        path = f'/api/stage-revisions/{draft["id"]}/handover/'

        def handover(recipient, revision):
            return self.client.post(path, {'manager': recipient.pk, 'expected_version': revision['version'],
                                           'reason': 'Shift coverage', 'idempotency_key': str(uuid4())}, format='json')

        for recipient in (inactive, reviewer, foreign):
            self.assertEqual(handover(recipient, draft).status_code, 400)
        primary = handover(first, draft)
        self.assertEqual(primary.status_code, 200, primary.data)
        secondary = handover(relief, primary.data)
        self.assertEqual(secondary.status_code, 200, secondary.data)
        self.assertEqual(secondary.data['draft_owner'], relief.id)
        self.assertEqual(len(secondary.data['handovers']), 2)
        returned = handover(first, secondary.data)
        self.assertEqual(returned.status_code, 200, returned.data)
        grant.active = False
        grant.save(update_fields=['active'])
        self.assertEqual(handover(relief, returned.data).status_code, 400)

    def test_platform_capabilities_are_explicit_and_revocable(self):
        manager, _ = self.account('manager', 'manager', self.station, self.station)
        reviewer, _ = self.account('reviewer', 'supervisor', self.station, self.station)
        platform = User.objects.create_superuser(username='platform', password='test-password')
        fields = ('access_administration', 'security_audit', 'security_monitoring')
        for actor in (manager, self.owner, reviewer, platform):
            self.client.force_authenticate(actor)
            identity = self.client.get('/api/auth/me/')
            self.assertEqual(identity.status_code, 200)
            self.assertEqual(identity.data['role'], actor.role)
            self.assertEqual(identity.data['platform_capabilities'], dict.fromkeys(fields, actor == platform))
        self.assertEqual(self.client.get('/api/security/monitor/').status_code, 200)
        self.assertEqual(self.client.get('/api/security/monitor/', HTTP_X_STATION_ID=str(self.station.id)).status_code, 404)
        platform.is_staff = False
        platform.save(update_fields=['is_staff'])
        self.client.force_authenticate(platform)
        self.assertEqual(self.client.get('/api/auth/me/').data['platform_capabilities'], dict.fromkeys(fields, False))
        self.assertEqual(self.client.get('/api/security/monitor/').status_code, 404)

    def test_boundary_dates_and_calendar_transitions(self):
        for day in ('0002-01-01', '9998-12-31', '2000-02-29', '2025-12-31'):
            with self.subTest(day=day):
                self.assertEqual(self.client.get(f'/api/trading-days/{day}/').status_code, 200)
                bank = self.client.get(f'/api/trading-days/{day}/bank-reconciliation/')
                self.assertEqual(bank.status_code, 200)
                self.assertGreater(bank.data['due_date'], day)
                self.assertEqual(self.client.get('/api/station/reports/periods/', {'start': day, 'end': day}).status_code, 200)
                self.assertEqual(self.client.get(f'/api/station/accounting-months/{day[:7]}/').status_code, 200)
        for day in ('0001-12-31', '9999-12-31', '2100-02-29'):
            with self.subTest(day=day):
                for route in ('', 'bank-reconciliation/'):
                    response = self.client.get(f'/api/trading-days/{day}/{route}')
                    self.assertEqual(response.status_code, 400)
                    self.assertIn('date', response.data)
                for route in ('reports/periods/', 'oversight/daily/', 'banking-obligations/'):
                    self.assertEqual(self.client.get(f'/api/station/{route}', {'start': day, 'end': day}).status_code, 400)
                self.assertEqual(self.client.post('/api/station/recalculate/', {'start': day, 'end': day}, format='json').status_code, 400)
        self.assertEqual(self.client.get('/api/station/accounting-months/9999-12/').status_code, 400)
        retry = self.client.post('/api/station/recalculate/', {'start': '2023-12-31', 'end': '2024-01-01'}, format='json')
        self.assertEqual([row['trading_date'].isoformat() for row in retry.data['results']], ['2023-12-31', '2024-01-01'])
