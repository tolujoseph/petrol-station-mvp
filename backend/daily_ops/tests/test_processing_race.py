"""Simultaneous corrections, price changes and recalculations must never leave a stale current result."""
import json
from datetime import date, timedelta
from threading import Barrier, Thread
from unittest import skipUnless

from django.db import connection, connections
from django.test import TransactionTestCase
from rest_framework.test import APIClient
from daily_ops.models import FinancialCalculation, PhysicalCalculation, ProductPrice, RecalculationObligation, StageRevision, User
from daily_ops.services.financial import calculate as financial
from daily_ops.services.physical import calculate as physical
from daily_ops.services.stages import official_revisions
from daily_ops.tests.petrol_station import DAY, PetrolStation


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row-lock semantics')
class ProcessingRaceTests(PetrolStation, TransactionTestCase):
    def together(self, user, posts):
        barrier, answers = Barrier(len(posts)), []
        def go(url, body):
            try:
                client = APIClient(raise_request_exception=False); client.force_authenticate(User.objects.get(pk=user.pk))
                barrier.wait(timeout=20)
                response = client.post(url, body, format='json')
                answers.append((url, response.status_code))
            finally:
                connections.close_all()
        threads = [Thread(target=go, args=post) for post in posts]
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=90)
        self.assertEqual(len(answers), len(posts))
        return answers

    def assert_current(self, days):
        self.station.refresh_from_db()
        plain = lambda value: json.loads(json.dumps(value))
        for text in days:
            day = date.fromisoformat(text)
            with self.subTest(day=text):
                fuel, money = PhysicalCalculation.objects.get(trading_date=day, current=True), FinancialCalculation.objects.get(trading_date=day, current=True)
                official = {row.stage: row for row in official_revisions(self.station).filter(day__trading_date=day)}
                self.assertEqual(plain(fuel.payload), plain(physical(official['operational'])))
                self.assertEqual(plain(money.payload), plain(financial(self.station, day, official['operational'], official.get('financial'), fuel)))
                self.assertEqual(money.physical_calculation_id, fuel.id)
                self.assertEqual(dict(RecalculationObligation.objects.filter(trading_date=day).values_list('stage', 'status')),
                                 {'physical': fuel.status, 'financial': money.status})

    def test_simultaneous_changes_leave_every_day_current(self):
        self.openings(tank='20000', first='0', second='0')
        days = [(date(2026, 2, 1) + timedelta(days=index)).isoformat() for index in range(10)]
        for index, day in enumerate(days):
            self.pumps_and_tank(day, tank=str(20000 - 100 * (index + 1)), first=str(100 * (index + 1)), second='0', confirmed_none=['deliveries'])
            if index < 9: self.cash_only('90000', '90000', day=day)
        for attempt in range(4):
            self.as_owner()
            fuel = self.create(days[1], reason=f'r{attempt}', expected_official_revision=self.official(days[1], 'operational').id)
            fuel = self.patch(fuel, confirmed_none=['deliveries'], readings=[
                {'tank': self.tank.id, 'closing': str(19800 - attempt)}, {'nozzle': self.nozzle.id, 'closing': str(200 + attempt)}, {'nozzle': self.second.id, 'closing': '0'}])
            for row in fuel['readings']: self.upload(fuel, row['id'])
            money = self.create(DAY, 'financial', reason=f'r{attempt}', expected_official_revision=self.official().id)
            price = ProductPrice.objects.get(kind='selling', is_current=True, effective_from='2026-01-01')
            answers = self.together(self.owner, [
                (f'/api/stage-revisions/{fuel["id"]}/submit/', {'expected_version': fuel['version']}),
                (f'/api/stage-revisions/{fuel["id"]}/submit/', {'expected_version': fuel['version']}),
                (f'/api/stage-revisions/{money["id"]}/submit/', {'expected_version': money['version']}),
                ('/api/station/prices/', {'product_type': 'PMS', 'kind': 'selling', 'amount': str(901 + attempt), 'effective_from': '2026-01-01', 'reason': 'x', 'expected_revision': price.id}),
                ('/api/station/recalculate/', {'start': days[0], 'end': days[-1]}), ('/api/station/alerts/', {'start': days[0], 'end': days[-1]}),
                (f'/api/trading-days/{days[5]}/physical/', {})])
            self.assertEqual([answer for answer in answers if answer[1] >= 400], [])
            self.assert_current(days)

    def test_one_draft_and_two_proposals_each_become_official_once(self):
        self.openings()
        draft = self.patch(self.create(DAY, 'financial'), financial_facts=self.sales_facts(), confirmed_none=['credit_sales'])
        answers = self.together(self.manager, [(f'/api/stage-revisions/{draft["id"]}/submit/', {'expected_version': draft['version']})] * 4)
        self.assertEqual({status for _, status in answers}, {200})
        self.assertEqual((StageRevision.objects.filter(status='submitted').count(), FinancialCalculation.objects.count()), (1, 1))
        base, proposals = self.official().id, []
        for reason in ('one', 'two'):
            proposals.append(self.send(self.create(DAY, 'financial', reason=reason, expected_official_revision=base)))
        answers = self.together(self.owner, [(f'/api/stage-revisions/{row["id"]}/publish-proposal/', {'expected_version': row['version']}) for row in proposals])
        self.assertEqual(sorted(status for _, status in answers), [200, 400])
