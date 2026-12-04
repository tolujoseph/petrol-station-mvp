from unittest.mock import patch
from uuid import uuid4
from django.test import TestCase
from rest_framework.test import APIClient
from daily_ops.models import AccessAdministrationEvent, Organization, OrganizationMembership, SecurityEvent, Station, StationAssignment, User


class AccessAdministrationTests(TestCase):
    def setUp(self):
        self.admin=User.objects.create_superuser(username='platform-admin',password='test-password')
        self.owner=User.objects.create_user(username='existing-owner',password='test-password',role='owner')
        self.station=Station.objects.create(name='Legacy station')
        self.owner.station=self.station; self.owner.save(update_fields=['station'])
        self.admin_client=APIClient(); self.admin_client.force_login(self.admin)
        self.owner_client=APIClient(); self.owner_client.force_login(self.owner)
        body={'name':'Explicit business','reason':'Verified owner documentation','idempotency_key':str(uuid4())}
        response=self.admin_client.post('/api/security/organizations/',body,format='json')
        self.assertEqual(response.status_code,201,response.data)
        self.organization=Organization.objects.get(pk=response.data['id'])

    def attach_body(self):
        return {'grants':[{'user_id':self.owner.id,'role':'owner'}],'reason':'Verified access','idempotency_key':str(uuid4())}

    def test_attach_requires_explicit_grants_and_revokes_existing_sessions(self):
        endpoint=f'/api/security/organizations/{self.organization.id}/stations/{self.station.id}/attach/'
        rejected=self.admin_client.post(endpoint,{'grants':[],'reason':'Missing','idempotency_key':str(uuid4())},format='json')
        self.assertEqual(rejected.status_code,400)
        self.station.refresh_from_db(); self.assertIsNone(self.station.organization_id)
        body=self.attach_body(); attached=self.admin_client.post(endpoint,body,format='json')
        self.assertEqual(attached.status_code,201,attached.data)
        self.assertEqual(self.admin_client.post(endpoint,body,format='json').status_code,200)
        self.station.refresh_from_db(); self.assertEqual(self.station.organization_id,self.organization.id)
        self.assertTrue(OrganizationMembership.objects.filter(organization=self.organization,user=self.owner,active=True).exists())
        self.assertTrue(StationAssignment.objects.filter(station=self.station,user=self.owner,active=True).exists())
        self.assertEqual(self.owner_client.get('/api/auth/me/').status_code,403)
        self.owner.refresh_from_db(); self.owner_client.force_login(self.owner)
        self.assertEqual(self.owner_client.get('/api/station/inventory/').status_code,200)
        self.assertTrue(SecurityEvent.objects.filter(action='organization.station_attached',station=self.station).exists())

    def test_owner_can_manage_manager_but_cannot_escalate_or_cross_station(self):
        endpoint=f'/api/security/organizations/{self.organization.id}/stations/{self.station.id}/attach/'
        self.admin_client.post(endpoint,self.attach_body(),format='json')
        self.owner.refresh_from_db(); self.owner_client.force_login(self.owner)
        manager=User.objects.create_user(username='new-manager',password='test-password',role='manager')
        OrganizationMembership.objects.create(organization=self.organization,user=manager,role='manager')
        access=f'/api/security/stations/{self.station.id}/access/'
        grant={'user_id':manager.id,'action':'grant','reason':'Assigned shift','idempotency_key':str(uuid4())}
        added=self.owner_client.post(access,grant,format='json')
        self.assertEqual(added.status_code,201,added.data)
        self.assertEqual(self.owner_client.post(access,grant,format='json').status_code,200)
        manager.refresh_from_db(); client=APIClient(); client.force_login(manager)
        self.assertEqual(client.get('/api/station/inventory/',HTTP_X_STATION_ID=str(self.station.id)).status_code,200)
        privileged=User.objects.create_user(username='other-owner',role='owner')
        attack={'user_id':privileged.id,'action':'grant','reason':'Attempt','idempotency_key':str(uuid4())}
        self.assertEqual(self.owner_client.post(access,attack,format='json').status_code,404)
        other=Station.objects.create(name='Unrelated station')
        self.assertEqual(self.owner_client.get(f'/api/security/stations/{other.id}/access/').status_code,404)
        revoke={'user_id':manager.id,'action':'revoke','reason':'Offboarded','idempotency_key':str(uuid4())}
        self.assertEqual(self.owner_client.post(access,revoke,format='json').status_code,201)
        self.assertEqual(client.get('/api/auth/me/').status_code,403)
        self.assertTrue(SecurityEvent.objects.filter(action='access.station_revoke',station=self.station).exists())

    def test_security_audit_failure_rolls_back_privileged_change(self):
        endpoint=f'/api/security/organizations/{self.organization.id}/stations/{self.station.id}/attach/'
        with patch('daily_ops.api.access_admin.emit',side_effect=RuntimeError('audit unavailable')):
            with self.assertRaises(RuntimeError): self.admin_client.post(endpoint,self.attach_body(),format='json')
        self.station.refresh_from_db(); self.assertIsNone(self.station.organization_id)
        self.assertFalse(StationAssignment.objects.filter(station=self.station).exists())
        self.assertFalse(AccessAdministrationEvent.objects.filter(station=self.station).exists())

    def test_organization_offboarding_revokes_all_station_grants_and_session(self):
        endpoint=f'/api/security/organizations/{self.organization.id}/stations/{self.station.id}/attach/'
        self.admin_client.post(endpoint,self.attach_body(),format='json')
        self.owner.refresh_from_db(); self.owner_client.force_login(self.owner)
        manager=User.objects.create_user(username='offboard-manager',password='test-password',role='manager')
        OrganizationMembership.objects.create(organization=self.organization,user=manager,role='manager')
        StationAssignment.objects.create(station=self.station,user=manager,role='manager')
        other=Station.objects.create(name='Second location',organization=self.organization)
        StationAssignment.objects.create(station=other,user=manager,role='manager')
        manager.refresh_from_db(); client=APIClient(); client.force_login(manager)
        self.assertEqual(client.get('/api/station/inventory/',HTTP_X_STATION_ID=str(other.id)).status_code,200)
        url=f'/api/security/organizations/{self.organization.id}/members/{manager.id}/deactivate/'
        data={'reason':'Employment ended','idempotency_key':str(uuid4())}
        self.assertEqual(self.owner_client.post(url,data,format='json').status_code,404)
        self.assertTrue(StationAssignment.objects.filter(station=other,user=manager,active=True).exists())
        result=self.admin_client.post(url,data,format='json')
        self.assertEqual(result.status_code,201,result.data); self.assertEqual(result.data['revoked_stations'],2)
        self.assertEqual(self.admin_client.post(url,data,format='json').status_code,200)
        self.assertEqual(client.get('/api/auth/me/').status_code,403)
        self.assertFalse(StationAssignment.objects.filter(user=manager,station__organization=self.organization,active=True).exists())
        self.assertFalse(OrganizationMembership.objects.get(user=manager,organization=self.organization).active)
        self.assertEqual(self.owner_client.post(f'/api/security/organizations/{self.organization.id}/members/{self.owner.id}/deactivate/',{'reason':'No','idempotency_key':str(uuid4())},format='json').status_code,404)

    def test_organization_suspension_revokes_sessions_and_reactivation_is_audited(self):
        attach=f'/api/security/organizations/{self.organization.id}/stations/{self.station.id}/attach/'
        self.admin_client.post(attach,self.attach_body(),format='json')
        self.owner.refresh_from_db(); self.owner_client.force_login(self.owner)
        endpoint=f'/api/security/organizations/{self.organization.id}/state/'
        suspend={'active':False,'reason':'Account suspended','idempotency_key':str(uuid4())}
        self.assertEqual(self.admin_client.post(endpoint,suspend,format='json').status_code,201)
        self.assertEqual(self.owner_client.get('/api/auth/me/').status_code,403)
        self.assertEqual(self.admin_client.post(endpoint,suspend,format='json').status_code,200)
        restore={'active':True,'reason':'Suspension lifted','idempotency_key':str(uuid4())}
        self.assertEqual(self.admin_client.post(endpoint,restore,format='json').status_code,201)
        self.owner.refresh_from_db(); self.owner_client.force_login(self.owner)
        self.assertEqual(self.owner_client.get('/api/station/inventory/').status_code,200)
        self.assertEqual(SecurityEvent.objects.filter(action='organization.state_changed',organization=self.organization).count(),2)
