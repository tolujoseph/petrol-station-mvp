from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient
from daily_ops.models import Organization, OrganizationMembership, Station, StationAssignment, User


class TenancyTests(TestCase):
    def setUp(self):
        self.org=Organization.objects.create(name='First business')
        self.other_org=Organization.objects.create(name='Other business')
        self.first=Station.objects.create(name='First',organization=self.org)
        self.second=Station.objects.create(name='Second',organization=self.org)
        self.foreign=Station.objects.create(name='Foreign',organization=self.other_org)
        self.owner=User.objects.create_user(username='tenant-owner',password='test-password',station=self.first,role='owner')
        OrganizationMembership.objects.create(organization=self.org,user=self.owner,role='owner')
        StationAssignment.objects.create(station=self.first,user=self.owner,role='owner')
        StationAssignment.objects.create(station=self.second,user=self.owner,role='owner')
        self.client=APIClient(); self.client.force_login(self.owner)

    def test_station_selection_requires_both_membership_and_explicit_assignment(self):
        first=self.client.get('/api/auth/stations/')
        self.assertEqual(first.status_code,200); self.assertEqual({row['id'] for row in first.data['stations']},{self.first.id,self.second.id})
        endpoint='/api/trading-days/2026-01-01/'
        self.assertEqual(self.client.get(endpoint,HTTP_X_STATION_ID=str(self.second.id)).status_code,200)
        self.assertEqual(self.client.get(endpoint,HTTP_X_STATION_ID=str(self.foreign.id)).status_code,404)
        StationAssignment.objects.create(station=self.foreign,user=self.owner,role='owner')
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(endpoint,HTTP_X_STATION_ID=str(self.foreign.id)).status_code,404)
        OrganizationMembership.objects.create(organization=self.other_org,user=self.owner,role='manager')
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(endpoint,HTTP_X_STATION_ID=str(self.foreign.id)).status_code,404)
        self.assertEqual(self.client.get(endpoint,HTTP_X_STATION_ID='not-a-number').status_code,404)

    def test_revoked_default_does_not_expose_data_and_other_grant_remains_selectable(self):
        StationAssignment.objects.filter(station=self.first,user=self.owner).update(active=False)
        self.assertEqual(self.client.get('/api/station/inventory/').status_code,404)
        stations=self.client.get('/api/auth/stations/')
        self.assertEqual(stations.status_code,200); self.assertEqual([r['id'] for r in stations.data['stations']],[self.second.id])
        self.assertEqual(self.client.get('/api/station/inventory/',HTTP_X_STATION_ID=str(self.second.id)).status_code,200)
        OrganizationMembership.objects.filter(organization=self.org,user=self.owner).update(active=False)
        self.assertEqual(self.client.get('/api/station/inventory/',HTTP_X_STATION_ID=str(self.second.id)).status_code,404)

    def test_unassigned_legacy_station_keeps_only_its_original_access(self):
        legacy=Station.objects.create(name='Legacy')
        user=User.objects.create_user(username='legacy-user',station=legacy,role='manager')
        client=APIClient(); client.force_authenticate(user)
        self.assertEqual(client.get('/api/station/inventory/').status_code,200)
        self.assertEqual(client.get('/api/station/inventory/',HTTP_X_STATION_ID=str(self.first.id)).status_code,404)
        self.assertIsNone(legacy.organization_id)

    def test_selected_station_applies_to_reports_even_with_forced_authentication(self):
        client=APIClient(); client.force_authenticate(self.owner)
        response=client.get('/api/station/reports/periods/?start=2026-01-01&end=2026-01-01',HTTP_X_STATION_ID=str(self.second.id))
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['station'],self.second.id)
        self.assertEqual(client.get('/api/station/exports/business-audit/?start=2026-01-01&end=2026-01-01',HTTP_X_STATION_ID=str(self.foreign.id)).status_code,404)

    def test_reviewer_can_read_daily_figures_and_change_none(self):
        from daily_ops.models import OperationalAlert
        supervisor=User.objects.create_user(username='tenant-supervisor',password='test-password',station=self.first,role='supervisor')
        OrganizationMembership.objects.create(organization=self.org,user=supervisor,role='supervisor')
        StationAssignment.objects.create(station=self.first,user=supervisor,role='supervisor')
        alert=OperationalAlert.objects.create(station=self.first,trading_date='2026-01-01',kind='cash')
        client=APIClient(); client.force_login(supervisor)
        self.assertEqual(client.get('/api/auth/me/').status_code,200)
        self.assertEqual(client.get('/api/station/alerts/').status_code,200)
        from uuid import uuid4
        review={'action':'acknowledge','reason':'Reviewed','idempotency_key':str(uuid4())}
        self.assertEqual(client.post(f'/api/station/alerts/{alert.id}/review/',review,format='json').status_code,201)
        day='/api/trading-days/2026-01-01/'
        for path in ('/api/station/inventory/',day,day+'physical/',day+'financial-reconciliation/','/api/station/bank-deposits/','/api/station/equipment/tanks/',
                     '/api/station/oversight/daily/?start=2026-01-01&end=2026-01-01','/api/station/reports/periods/?start=2026-01-01&end=2026-01-01'):
            with self.subTest(path): self.assertEqual(client.get(path).status_code,200)
        for path in ('/api/station/notification-recipients/','/api/station/exports/business-audit/?start=2026-01-01&end=2026-01-01'):
            with self.subTest(path): self.assertEqual(client.get(path).status_code,404)
        for path in (day+'physical/',day+'financial-reconciliation/',day+'operational/draft/',day+'equipment-resolution/','/api/station/bank-deposits/',
                     '/api/station/equipment/tanks/','/api/station/prices/','/api/station/openings/','/api/station/recalculate/'):
            with self.subTest(path): self.assertEqual(client.post(path,{},format='json').status_code,404)
        # Another station stays closed.
        self.assertEqual(client.get('/api/station/inventory/',HTTP_X_STATION_ID=str(self.second.id)).status_code,404)

    def test_access_changes_revoke_session_and_inactive_account_is_rejected(self):
        assignment=StationAssignment.objects.get(station=self.second,user=self.owner)
        assignment.active=False; assignment.save(update_fields=['active'])
        self.assertEqual(self.client.get('/api/auth/me/').status_code,403)
        self.owner.refresh_from_db(); self.client.force_login(self.owner)
        self.assertEqual(self.client.get('/api/auth/me/').status_code,200)
        self.owner.is_active=False; self.owner.save(update_fields=['is_active'])
        self.assertEqual(self.client.get('/api/auth/me/').status_code,403)

    def test_permission_and_role_changes_revoke_existing_session(self):
        from django.contrib.auth.models import Permission
        permission=Permission.objects.first()
        self.owner.user_permissions.add(permission)
        self.assertEqual(self.client.get('/api/auth/me/').status_code,403)
        self.owner.refresh_from_db(); self.client.force_login(self.owner)
        self.owner.role='manager'; self.owner.save(update_fields=['role'])
        self.assertEqual(self.client.get('/api/auth/me/').status_code,403)


class TenancyMigrationTests(TransactionTestCase):
    def tearDown(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        executor=MigrationExecutor(connection); executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_legacy_station_and_user_are_preserved_without_inventing_organization(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        old=[('daily_ops','0057_notificationrecipientchange')]
        new=[('daily_ops','0059_user_access_version')]
        executor=MigrationExecutor(connection); executor.migrate(old); apps=executor.loader.project_state(old).apps
        station=apps.get_model('daily_ops','Station').objects.create(name='Legacy station')
        user=apps.get_model('daily_ops','User').objects.create(username='legacy-preserved',station_id=station.id,role='owner')
        executor=MigrationExecutor(connection); executor.migrate(new); apps=executor.loader.project_state(new).apps
        saved=apps.get_model('daily_ops','Station').objects.get(pk=station.id)
        account=apps.get_model('daily_ops','User').objects.get(pk=user.id)
        self.assertIsNone(saved.organization_id); self.assertEqual(account.station_id,station.id); self.assertEqual(account.role,'owner')
        self.assertFalse(apps.get_model('daily_ops','OrganizationMembership').objects.exists())
