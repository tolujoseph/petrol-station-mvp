"""The owner's own controls: setup, the first day, people and the activity log."""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from daily_ops.models import (Nozzle, Organization, OrganizationMembership, ProductPrice, Pump, PumpTankMapping, StageRevision, Station,
                              StationAssignment, Tank, TradingDay, User, VerifiedOpening)
from daily_ops.services.stage_deadlines import LAGOS
from daily_ops.services.stages import capture_equipment_snapshot

GOOD = 'a-long-local-phrase-7'


class ControlCase(TestCase):
    """A station with no organisation, as the first live station is."""

    def setUp(self):
        self.today = timezone.localdate(timezone=LAGOS)
        self.station = Station.objects.create(name='Plain')
        self.owner = self.person('plain-owner', 'owner')
        self.manager = self.person('plain-manager', 'manager')
        self.tank = Tank.objects.create(station=self.station, label='Pit 1', product_type='PMS')
        self.pump = Pump.objects.create(station=self.station, label='Pump 1', product_type='PMS')
        PumpTankMapping.objects.create(pump=self.pump, tank=self.tank, effective_from=self.today, recorded_by=self.owner)
        self.nozzle = Nozzle.objects.create(pump=self.pump, label='Nozzle A')
        capture_equipment_snapshot(self.station, self.owner, self.today - timedelta(days=5))
        self.api = self.signed_in(self.owner)

    def person(self, username, role, station=None):
        return User.objects.create_user(username=username, password=GOOD, station=station or self.station, role=role)

    def signed_in(self, user, password=GOOD):
        client = APIClient()
        self.assertTrue(client.login(username=user.username, password=password))
        return client

    def post(self, path, body, status, client=None):
        response = (client or self.api).post(path, body, format='json')
        self.assertEqual(response.status_code, status, response.data)
        return response.data


class SetupAndStartTests(ControlCase):
    def readings(self, **change):
        return {'date': str(self.today), 'readings': [{'nozzle': self.nozzle.id, 'reading': '500'}, {'tank': self.tank.id, 'reading': '20000'}], **change}

    def test_setup_says_what_is_missing_and_what_is_done(self):
        found = self.api.get('/api/station/setup/').data
        self.assertEqual((found['start_date'], found['tanks'], found['pumps'], found['nozzles'], found['managers']), (None, 1, 1, 1, 1))
        self.assertEqual(found['tanks_without_size'], ['Pit 1'])
        self.assertEqual([(row['kind'], row['amount']) for row in found['prices']], [('selling', None), ('landing', None)])
        ProductPrice.objects.create(station=self.station, product_type='PMS', kind='selling', amount='900', effective_from=self.today, created_by=self.owner)
        Tank.objects.update(capacity=30000)
        found = self.api.get('/api/station/setup/').data
        self.assertEqual(found['tanks_without_size'], [])
        self.assertEqual(str(found['prices'][0]['amount']), '900.00')

    def test_every_reading_starts_the_station_once(self):
        listed = self.api.get('/api/station/start/').data
        self.assertEqual([row['name'] for row in listed['nozzles'] + listed['tanks']], ['Pump 1, Nozzle A', 'Pit 1'])
        self.post('/api/station/start/', self.readings(), 201)
        self.station.refresh_from_db()
        self.assertEqual(self.station.operational_cutover, self.today)
        self.assertEqual({row.reading for row in VerifiedOpening.objects.all()}, {500, 20000})
        self.assertEqual({row.verified_by for row in VerifiedOpening.objects.all()}, {self.owner})
        self.post('/api/station/start/', self.readings(), 400)
        self.assertEqual(VerifiedOpening.objects.count(), 2)

    def test_a_missing_reading_saves_nothing_and_zero_is_a_reading(self):
        answer = self.post('/api/station/start/', self.readings(readings=[{'nozzle': self.nozzle.id, 'reading': '500'}]), 400)
        self.assertIn('1 reading still missing', str(answer))
        self.assertEqual(VerifiedOpening.objects.count(), 0)
        self.station.refresh_from_db(); self.assertIsNone(self.station.operational_cutover)
        self.post('/api/station/start/', self.readings(readings=[{'nozzle': self.nozzle.id, 'reading': '0'}, {'tank': self.tank.id, 'reading': '0'}]), 201)

    def test_dates_that_cannot_be_a_first_day_are_refused(self):
        self.post('/api/station/start/', self.readings(date=str(self.today + timedelta(days=2))), 400)
        self.post('/api/station/start/', self.readings(date=str(self.today - timedelta(days=30))), 400)
        day = TradingDay.objects.create(station=self.station, trading_date=self.today)
        StageRevision.objects.create(day=day, stage='financial', created_by=self.manager, draft_owner=self.manager)
        self.assertIn('already started', str(self.post('/api/station/start/', self.readings(), 400)))
        self.assertEqual(self.api.get('/api/station/start/').data['records_from_date'], [self.today])
        self.assertEqual(VerifiedOpening.objects.count(), 0)

    def test_equipment_of_another_station_is_refused(self):
        other = Station.objects.create(name='Other')
        theirs = Tank.objects.create(station=other, label='Theirs', product_type='PMS')
        body = self.readings()
        body['readings'].append({'tank': theirs.id, 'reading': '5'})
        self.post('/api/station/start/', body, 400)
        self.assertEqual(VerifiedOpening.objects.count(), 0)


class PeopleTests(ControlCase):
    def test_an_owner_adds_a_manager_who_can_sign_in_at_a_station_with_no_organisation(self):
        made = self.post('/api/station/people/', {'username': 'new-manager', 'name': 'Ade', 'role': 'manager', 'password': GOOD}, 201)
        self.assertTrue(made['active'])
        self.assertNotIn('password', made)
        self.assertEqual(self.signed_in(User.objects.get(pk=made['id'])).get('/api/auth/stations/').data['stations'][0]['id'], self.station.id)
        self.assertIn('new-manager', [row['username'] for row in self.api.get('/api/station/people/').data])

    def test_an_owner_cannot_make_an_owner_or_reuse_a_name_or_a_weak_password(self):
        base = {'username': 'someone', 'role': 'manager', 'password': GOOD}
        for change in ({'role': 'owner'}, {'username': 'PLAIN-manager'}, {'password': '12345678'}, {'username': 'has space'}):
            self.post('/api/station/people/', {**base, **change}, 400)
        self.assertEqual(User.objects.count(), 2)

    def test_a_new_password_and_switching_off_end_the_sessions_in_use(self):
        path = f'/api/station/people/{self.manager.id}/'
        theirs = self.signed_in(self.manager)
        self.post(path, {'action': 'password', 'password': 'another-long-phrase-8'}, 200)
        self.assertIn(theirs.get('/api/auth/stations/').status_code, (401, 403))
        theirs = self.signed_in(self.manager, 'another-long-phrase-8')
        self.assertFalse(self.post(path, {'action': 'off'}, 200)['active'])
        self.assertIn(theirs.get('/api/auth/stations/').status_code, (401, 403))
        self.assertFalse(APIClient().login(username='plain-manager', password='another-long-phrase-8'))
        self.assertTrue(self.post(path, {'action': 'on'}, 200)['active'])
        self.signed_in(self.manager, 'another-long-phrase-8')

    def test_owners_and_people_elsewhere_are_out_of_reach(self):
        second = self.person('second-owner', 'owner')
        other = Station.objects.create(name='Other')
        theirs = self.person('other-manager', 'manager', other)
        staff = self.person('staff-manager', 'manager'); staff.is_staff = True; staff.save()
        for user in (self.owner, second, theirs, staff):
            self.post(f'/api/station/people/{user.id}/', {'action': 'password', 'password': 'another-long-phrase-8'}, 404)
            user.refresh_from_db(); self.assertTrue(user.check_password(GOOD))
        self.assertNotIn('other-manager', [row['username'] for row in self.api.get('/api/station/people/').data])

    def test_someone_who_also_works_for_another_business_is_not_changed(self):
        first, second = (Organization.objects.create(name=name) for name in ('First', 'Second'))
        here, there = Station.objects.create(name='Here', organization=first), Station.objects.create(name='There', organization=second)
        owner, shared = self.person('org-owner', 'owner', here), self.person('shared-manager', 'manager', here)
        for user, station in ((owner, here), (shared, here), (shared, there)):
            OrganizationMembership.objects.create(organization=station.organization, user=user, role=user.role)
            StationAssignment.objects.create(station=station, user=user, role=user.role)
        api = self.signed_in(owner)
        self.post(f'/api/station/people/{shared.id}/', {'action': 'password', 'password': 'another-long-phrase-8'}, 400, api)
        shared.refresh_from_db(); self.assertTrue(shared.check_password(GOOD))
        made = self.post('/api/station/people/', {'username': 'org-reviewer', 'role': 'supervisor', 'password': GOOD}, 201, api)
        self.assertTrue(StationAssignment.objects.get(user_id=made['id']).active)
        self.assertFalse(self.post(f'/api/station/people/{made["id"]}/', {'action': 'off'}, 200, api)['active'])
        self.assertTrue(self.post(f'/api/station/people/{made["id"]}/', {'action': 'on'}, 200, api)['active'])

    def test_own_password_needs_the_present_one_and_keeps_this_session(self):
        elsewhere = self.signed_in(self.owner)
        self.post('/api/auth/password/', {'current': 'wrong', 'password': 'another-long-phrase-8'}, 400)
        self.post('/api/auth/password/', {'current': GOOD, 'password': 'another-long-phrase-8'}, 200)
        self.assertEqual(self.api.get('/api/auth/stations/').status_code, 200)
        self.assertIn(elsewhere.get('/api/auth/stations/').status_code, (401, 403))


class ActivityTests(ControlCase):
    def test_the_log_says_who_did_what_in_plain_words(self):
        manager = self.signed_in(self.manager)
        self.post('/api/station/prices/', {'product_type': 'PMS', 'kind': 'selling', 'amount': '900', 'effective_from': str(self.today - timedelta(days=1)), 'reason': 'First'}, 201)
        self.post('/api/station/prices/', {'product_type': 'PMS', 'kind': 'selling', 'amount': '950', 'effective_from': str(self.today), 'reason': 'Road price'}, 201, manager)
        self.post(f'/api/trading-days/{self.today}/financial/draft/', {}, 201, manager)
        self.post('/api/station/people/', {'username': 'new-manager', 'role': 'manager', 'password': GOOD}, 201)
        rows = self.api.get('/api/station/activity/').data['results']
        said = [(row['person'], row['text']) for row in rows]
        self.assertIn(('plain-manager', 'Set the petrol (PMS) selling price from ₦900 to ₦950'), said)
        self.assertIn(('plain-manager', 'Started the money records, not sent yet'), said)
        self.assertIn(('plain-owner', 'Added new-manager'), said)
        self.assertIn(('plain-manager', 'Signed in'), said)
        self.assertEqual([row['at'] for row in rows], sorted((row['at'] for row in rows), reverse=True))
        only = self.api.get('/api/station/activity/', {'person': self.manager.id, 'kind': 'price'}).data
        self.assertEqual([row['text'] for row in only['results']], ['Set the petrol (PMS) selling price from ₦900 to ₦950'])
        self.assertNotIn(GOOD, str(rows))

    def test_only_this_station_and_a_bounded_time(self):
        other = Station.objects.create(name='Other')
        them = self.person('other-owner', 'owner', other)
        ProductPrice.objects.create(station=other, product_type='PMS', kind='selling', amount='1', effective_from=self.today, created_by=them)
        self.signed_in(them)
        self.assertNotIn('other-owner', {row['person'] for row in self.api.get('/api/station/activity/').data['results']})
        for bad in ({'start': '2026-01-01', 'end': '2026-12-01'}, {'kind': 'x'}, {'page': '0'}, {'person': 'me'}):
            self.assertEqual(self.api.get('/api/station/activity/', bad).status_code, 400, bad)

    def test_managers_and_reviewers_have_none_of_these_controls(self):
        for role in ('manager', 'supervisor'):
            client = self.signed_in(self.person(f'refused-{role}', role))
            for path in ('setup/', 'start/', 'activity/', 'people/'):
                self.assertEqual(client.get('/api/station/' + path).status_code, 404, path)
            for path, body in (('start/', {'date': str(self.today), 'readings': []}), ('people/', {'username': 'x1', 'role': 'manager', 'password': GOOD}),
                               (f'people/{self.manager.id}/', {'action': 'off'})):
                self.assertEqual(client.post('/api/station/' + path, body, format='json').status_code, 404, path)
