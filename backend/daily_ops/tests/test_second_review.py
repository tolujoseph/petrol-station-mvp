"""An uncertain or impossible entry never takes a provable shortage off the owner's list.

Fuel day: the tank goes from 1,000 L to 0, the pumps show 500 L at N900 (N450,000) and N50,000
is handed in, so 500 L and N400,000 are missing. Money day: 1,000 L leaves and is pumped
(N900,000), N500,000 is recorded and N300,000 counted, so N400,000 and N200,000 are missing.
"""
from datetime import date, timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.db import transaction
from django.utils import timezone
from daily_ops.models import (FinancialCalculation, FinancialFieldVersion, OperationalAlert, PhysicalCalculation, ProductPrice, RecalculationObligation, StageDelivery,
                              StageMovement, StageRevision, Tank, VerifiedOpening)
from daily_ops.tests.petrol_station import DAY, NO_SALES
from daily_ops.tests.test_review_findings import NEXT, ReviewCase

BEFORE = '2026-01-31'


class DoubtfulFuelTests(ReviewCase):
    def setUp(self):
        super().setUp()
        self.small(sold='500'); self.cash_only('50000', '50000')

    def saved(self, *moves, deliveries=()):
        """Add rows to the record already official, as an older one could hold them."""
        revision = self.official(stage='operational')
        for tank, kind, quantity, metered in moves:
            StageMovement.objects.create(revision=revision, tank=tank or self.tank, kind=kind, quantity=quantity, through_nozzle=metered, description='x')
        for tank, day, received in deliveries:
            StageDelivery.objects.create(revision=revision, tank=tank or self.tank, delivery_date=day, purchased=received, received=received)
        return self.recalculate()

    def high(self): return {item['code']: item for item in self.attention() if item['severity'] == 'high'}

    def test_known_shortages_without_any_entry(self):
        high = self.high()
        self.money_is(high['fuel_shortage']['litres'], '500'); self.money_is(high['sales_shortfall']['amount'], '400000')

    def test_return_not_tied_to_a_nozzle(self):
        result = self.saved((None, 'return', '1', False)); high = self.high()
        # 499 L x 900 = 449,100, less 50,000.
        self.money_is(result['products'][0]['pump_shortage_at_least'], '399100'); self.assertIsNone(result['products'][0]['pump_shortage'])
        self.money_is(result['products'][0]['pump_revenue_at_least'], '449100')
        tank = self.physical()['tank_groups'][0]
        self.money_is(tank['raw_shortage_at_least'], '500'); self.assertIsNone(tank['raw_difference']); self.assertTrue(tank['raw_shortage_at_least_exceeds_tolerance'])
        self.money_is(high['fuel_shortage']['litres'], '500'); self.assertTrue(high['fuel_shortage']['at_least']); self.assertIn('at least 500 L', high['fuel_shortage']['message'])
        self.money_is(high['sales_shortfall']['amount'], '399100')
        alerts = self.alerts()
        self.assertTrue(alerts[('raw_physical', str(self.tank.id))].details['at_least']); self.assertTrue(alerts[('pump_financial', 'PMS')].details['at_least'])

    def test_delivery_dated_the_day_before(self):
        result = self.saved(deliveries=[(None, BEFORE, '1')]); high = self.high()
        # The pumps do not depend on the delivery, so the money stays exact.
        self.money_is(result['products'][0]['pump_shortage'], '400000'); self.money_is(result['station']['pump_net_discrepancy'], '400000')
        self.money_is(high['fuel_shortage']['litres'], '500'); self.money_is(high['sales_shortfall']['amount'], '400000')

    def test_own_use_above_what_left_the_tank(self):
        result = self.saved((None, 'generator', '1001', False)); high = self.high()
        self.money_is(result['products'][0]['pump_shortage'], '400000'); self.assertIsNone(self.physical()['tank_groups'][0]['raw_shortage_at_least'])
        entry = high['movement_exceeds_fuel']
        self.money_is(entry['litres'], '1001'); self.money_is(entry['moved_litres'], '1000'); self.assertIn('larger than the fuel that moved', entry['message'])
        self.assertIn(('stock_movement', str(self.tank.id)), self.alerts()); self.money_is(high['sales_shortfall']['amount'], '400000')

    def test_return_above_what_the_nozzles_pumped(self):
        result = self.saved((None, 'return', '501', True)); high = self.high()
        self.assertIsNone(result['products'][0]['pump_shortage_at_least'])
        self.money_is(high['movement_exceeds_fuel']['litres'], '501'); self.money_is(high['movement_exceeds_fuel']['moved_litres'], '500')
        self.money_is(high['fuel_shortage']['litres'], '500')

    def test_own_use_lowers_the_least_shortage_beside_a_doubtful_delivery(self):
        # 1,000 - 500 - 100 = 400.
        self.saved((None, 'generator', '100', False), deliveries=[(None, BEFORE, '50')])
        self.money_is(self.physical()['tank_groups'][0]['raw_shortage_at_least'], '400')

    def test_least_shortage_of_one_litre_is_within_tolerance(self):
        self.saved((None, 'generator', '499', False), deliveries=[(None, BEFORE, '50')])
        tank = self.physical()['tank_groups'][0]
        self.money_is(tank['raw_shortage_at_least'], '1'); self.assertIs(tank['raw_shortage_at_least_exceeds_tolerance'], False)
        self.assertNotIn('fuel_shortage', self.high())

    def test_no_single_fuel_entry_quietens_either_shortage(self):
        spare = Tank.objects.create(station=self.station, label='Spare', product_type='PMS')
        cases = [([(tank, kind, quantity, metered)], []) for tank in (None, spare) for kind in ('return', 'other', 'generator', 'vehicle', 'calibration')
                 for quantity in ('1', '1000000') for metered in (True, False)]
        cases += [([], [(tank, day, quantity)]) for tank in (None, spare) for day in (BEFORE, DAY) for quantity in ('1', '1000000')]
        for moves, deliveries in cases:
            with self.subTest(moves=[(bool(row[0]), *row[1:]) for row in moves], deliveries=[(bool(row[0]), *row[1:]) for row in deliveries]), transaction.atomic():
                self.saved(*moves, deliveries=deliveries); codes = set(self.high())
                self.assertTrue(codes & {'fuel_shortage', 'movement_exceeds_fuel'}, codes)
                self.assertTrue(codes & {'sales_shortfall', 'movement_exceeds_fuel'}, codes)
                transaction.set_rollback(True)


class RefusedFuelTests(ReviewCase):
    def refused(self, status=400, **rows):
        self.openings(tank='1000', first='0', second='0')
        rev = self.patch(self.create(), **{'confirmed_none': [] if 'deliveries' in rows else ['deliveries'], **rows}, readings=[
            {'tank': self.tank.id, 'closing': '0'}, {'nozzle': self.nozzle.id, 'closing': '500'}, {'nozzle': self.second.id, 'closing': '0'}])
        for row in rev['readings']: self.upload(rev, row['id'])
        return rev, self.send(rev, status)

    def move(self, kind, quantity, metered): return {'tank': self.tank.id, 'kind': kind, 'quantity': quantity, 'through_nozzle': metered, 'description': 'x'}

    def test_return_without_a_nozzle(self):
        rev, answer = self.refused(movements=[self.move('return', '1', False)])
        row, = answer['missing_answers']
        self.assertEqual((row['code'], row['category'], row['fact'], row['movement']), ('return_nozzle', 'movements', None, rev['movements'][0]['id']))

    def test_delivery_on_another_date(self):
        rev, answer = self.refused(deliveries=[{'tank': self.tank.id, 'delivery_date': BEFORE, 'purchased': '1', 'received': '1'}])
        row, = answer['missing_answers']
        self.assertEqual((row['code'], row['category'], row['fact'], row['delivery']), ('delivery_date', 'deliveries', None, rev['deliveries'][0]['id']))

    def test_returns_and_metered_use_together_above_the_meter(self):
        rev, answer = self.refused(movements=[self.move('generator', '100', True), self.move('return', '401', True)])
        row, = answer['missing_answers']
        self.assertEqual((row['code'], row['category'], row['movement'], row['tank']), ('movement_exceeds_meter', 'movements', rev['movements'][1]['id'], self.tank.id))
        self.assertIn('501.00 L', row['message']); self.assertIn('500.00 L', row['message'])

    def test_exactly_the_metered_litres_and_own_use_above_the_tank_are_accepted(self):
        for move in (self.move('return', '500', True), self.move('generator', '1001', False)):
            with self.subTest(move=move['kind']), transaction.atomic():
                self.refused(200, movements=[move]); transaction.set_rollback(True)

    def test_tank_not_in_use(self):
        spare = Tank.objects.create(station=self.station, label='Spare', product_type='PMS')
        _, answer = self.refused(movements=[{**self.move('generator', '1', False), 'tank': spare.id}])
        self.assertIn('movements', answer)


class DoubtfulMoneyTests(ReviewCase):
    def test_no_single_money_entry_quietens_a_shortage(self):
        self.small()
        cash_answers = {'cash_shortfall', 'negative_expected_cash', 'incomplete_answer'}
        sales_answers = {'sales_shortfall', 'incomplete_answer'}
        for quantity in ('1', '10000000'):
            for kind, extra, needed in (
                    ('expense', {'payment_method': 'unknown', 'description': 'x'}, cash_answers), ('expense', {'payment_method': 'cash', 'description': 'x'}, cash_answers),
                    ('expense', {'payment_method': 'pos', 'description': 'x'}, {'cash_shortfall'}), ('other', {}, cash_answers), ('other', {}, sales_answers),
                    ('pos_sales', {'product_unknown': True}, {'cash_shortfall'}), ('pos_sales', {'product_type': 'PMS'}, {'cash_shortfall'}),
                    ('credit_sales', {'product_unknown': True, 'recipient': 'x'}, {'cash_shortfall'}),
                    *[(name, {}, need) for name in ('repayment', 'deposit', 'owner_drawing', 'imprest', 'internal_transfer') for need in ({'cash_shortfall'}, {'sales_shortfall'})]):
                with self.subTest(kind=kind, quantity=quantity, extra=extra, needed=needed), transaction.atomic():
                    self.cash_only('500000', '300000', none=self.no_except(kind), extra=[{'classification': kind, 'amount': quantity, **extra}])
                    codes = {item['code'] for item in self.attention() if item['severity'] == 'high'}
                    self.assertTrue(codes & needed, codes)
                    transaction.set_rollback(True)

    def test_uncertain_amount_large_enough_to_cover_a_shortage_is_high_and_says_so(self):
        self.small(); self.cash_only('900000', '700000', none=self.no_except('expense'),
                                     extra=[{'classification': 'expense', 'amount': '200000', 'payment_method': 'unknown', 'description': 'x'}])
        item, = self.found('incomplete_answer')
        self.assertEqual(item['severity'], 'high'); self.assertIn('counted cash would be ₦200,000 less than expected', item['message'])
        self.money_is(self.result()['cash']['cash_shortage_before_uncertain'], '200000')

    def test_station_total_is_mentioned_beside_one_fuel(self):
        self.add_diesel()
        # Petrol 90 - 50 - 35 = 5; diesel 100 - 65 - 35 = 0; station 190 - 115 - 35 = 40 (thousand).
        self.money(facts=[{'classification': 'gross_cash_sales', 'amount': '50000', 'product_type': 'PMS'}, {'classification': 'gross_cash_sales', 'amount': '65000', 'product_type': 'AGO'},
                          {'classification': 'other', 'amount': '35000'}, {'classification': 'actual_remaining_cash', 'amount': '115000'}], none=NO_SALES)
        item, = self.found('sales_shortfall')
        self.money_is(item['amount'], '5000'); self.assertIn('Whole station, net of all fuels: at least ₦40,000 less', item['message'])
        self.money_is(self.alerts()[('pump_financial', 'PMS')].details['station_net_at_least'], '40000')

    def test_repayment_and_expenses_are_disclosed_and_the_least_cash_message_keeps_its_note(self):
        self.small()
        self.cash_only('900000', '700000', none=self.no_except('expense'), extra=[
            {'classification': 'repayment', 'amount': '5000', 'recipient': 'Ade Farms'}, {'classification': 'deposit', 'amount': '40000'}, {'classification': 'other', 'amount': '10'},
            {'classification': 'expense', 'amount': '3000', 'payment_method': 'cash', 'description': 'Repairs', 'recipient': 'Musa'}, {'classification': 'expense', 'amount': '2000', 'payment_method': 'pos', 'description': 'Fuses'}])
        paid, = self.found('repayment')
        self.assertEqual((paid['severity'], paid['customers']), ('low', [{'name': 'Ade Farms', 'amount': '5000.00'}])); self.money_is(paid['amount'], '5000')
        self.assertIn('by transfer', paid['message'])
        spent, = self.found('expenses')
        self.money_is(spent['amount'], '5000'); self.money_is(spent['cash_amount'], '3000'); self.assertEqual(spent['severity'], 'low')
        self.assertEqual(spent['expenses'], [{'description': 'Repairs, Musa', 'amount': '3000.00', 'payment_method': 'cash'}, {'description': 'Fuses', 'amount': '2000.00', 'payment_method': 'pos'}])
        cash, = self.found('cash_shortfall')
        # 900,000 - 3,000 - 10 - 700,000 = 196,990.
        self.money_is(cash['amount'], '196990'); self.assertIn('Not counted in this figure: credit repayments ₦5,000, deposits ₦40,000.', cash['message'])
        self.assertEqual(self.found('repayment', product='PMS') + self.found('expenses', product='PMS'), [])


class OpeningRouteTests(ReviewCase):
    def post(self, status, **values):
        self.as_owner()
        answer = self.api.post('/api/station/openings/', {'nozzle': self.nozzle.id, 'reading': '0', 'reason': 'New meter', **values}, format='json')
        self.assertEqual(answer.status_code, status, answer.data); self.as_manager()
        return answer.data

    def test_opening_that_would_not_be_used_is_refused(self):
        self.small(tank='900', sold='100')
        self.assertIn(DAY, self.post(400, trading_date=NEXT)['detail'])
        self.post(400, trading_date=NEXT, nozzle=None, tank=self.tank.id)
        self.post(201, trading_date=NEXT, meter_replaced=True)
        self.assertIn('replaced meter', self.post(400, trading_date=NEXT, reading='5')['detail'])
        self.assertEqual(VerifiedOpening.objects.filter(trading_date=NEXT).count(), 1)
        self.post(201, trading_date=DAY, reading='1')

    def test_replacement_in_the_future_is_refused(self):
        self.small(tank='900', sold='100')
        self.assertIn('trading_date', self.post(400, trading_date=(timezone.localdate() + timedelta(days=2)).isoformat(), meter_replaced=True))

    def later(self, status):
        rev = self.patch(self.create('2026-02-05'), confirmed_none=['deliveries'], readings=[
            {'tank': self.tank.id, 'closing': '860'}, {'nozzle': self.nozzle.id, 'closing': '40'}, {'nozzle': self.second.id, 'closing': '0'}])
        for row in rev['readings']: self.upload(rev, row['id'])
        return self.send(rev, status)

    def test_replacement_on_an_unrecorded_day_opens_the_next_recorded_one(self):
        self.small(tank='900', sold='100'); self.post(201, trading_date='2026-02-03', meter_replaced=True)
        row, = [row for row in self.later(200)['readings'] if row['nozzle'] == self.nozzle.id]
        self.assertEqual((row['opening'], row['opening_gap']), ('0.00', True))

    def test_two_replacements_since_the_last_reading_need_the_right_date(self):
        self.small(tank='900', sold='100')
        for day in ('2026-02-03', '2026-02-04'): self.post(201, trading_date=day, meter_replaced=True)
        self.assertIn('must date the one now in use 2026-02-05', self.later(400)['detail'])
        self.assertIsNotNone(self.api.get('/api/trading-days/2026-02-05/').data)


class OwnerListTests(ReviewCase):
    def test_a_managers_cut_stays_listed_until_an_owner_acts(self):
        def price(amount, user, day):
            return ProductPrice.objects.create(station=self.station, product_type='PMS', kind='selling', amount=amount, effective_from=day, created_by=user)
        cut = price('880', self.manager, DAY)
        for offset in range(3): self.cash_only('1', '1', day=(date(2026, 2, 1) + timedelta(days=offset)).isoformat())
        first, = self.found('price_set_by_manager'); later, = self.found('price_set_by_manager', NEXT)
        self.assertEqual((first['severity'], later['severity'], later['since'], 'since' in first), ('medium', 'low', DAY, False))
        self.money_is(later['old_price'], '900'); self.money_is(later['new_price'], '880')
        self.assertEqual(self.found('price_set_by_manager', NEXT, product='AGO'), [])
        with transaction.atomic():
            OperationalAlert.objects.create(station=self.station, trading_date=DAY, kind='price_change', subject='PMS', active=False, review_status='resolved', details={'price_id': cut.id})
            self.assertEqual(self.found('price_set_by_manager', NEXT), []); transaction.set_rollback(True)
        price('880', self.owner, '2026-02-03')
        self.assertEqual(len(self.found('price_set_by_manager', NEXT)), 1); self.assertEqual(self.found('price_set_by_manager', '2026-02-03'), [])

    def test_a_managers_rise_is_not_carried(self):
        ProductPrice.objects.create(station=self.station, product_type='PMS', kind='selling', amount='950', effective_from=DAY, created_by=self.manager)
        self.cash_only('1', '1', day=NEXT)
        self.assertEqual(self.found('price_set_by_manager', NEXT), [])

    def test_line_added_after_the_record_was_started_is_not_called_left_blank(self):
        self.small()
        rev = self.patch(self.create(DAY, 'financial'), confirmed_none=self.no_except('pos_sales'), financial_facts=[
            {'classification': 'gross_cash_sales', 'amount': '900000', 'product_type': 'PMS'}, {'classification': 'pos_sales', 'amount': '0'}, {'classification': 'actual_remaining_cash', 'amount': '900000'}])
        FinancialFieldVersion.objects.create(station=self.station, name='Zenith POS', classification='pos_sales', effective_from=DAY, created_by=self.owner)
        self.send(rev)
        item, = self.found('blank_line')
        self.assertIn('was not filled in', item['message']); self.assertNotIn('left blank', item['message'])
        self.assertTrue(self.result()['incomplete'][0]['added_later'])


class FailingDayTests(ReviewCase):
    def setUp(self):
        super().setUp()
        for index in range(3): self.cash_only('90000', '90000', day=(date(2026, 2, 1) + timedelta(days=index)).isoformat())
        from daily_ops.services import processing
        real = processing.financial_day
        def broken(station, day, actor, **options):
            if str(day) == self.bad: raise RuntimeError('broken')
            return real(station, day, actor, **options)
        self.bad = NEXT; self.breaking = patch('daily_ops.services.processing.financial_day', side_effect=broken)

    def test_follow_on_passes_a_failing_day(self):
        self.as_owner()
        with patch('daily_ops.services.processing.MAX_FOLLOWING_DAYS', 1), self.breaking, self.assertLogs('daily_ops.services.processing', 'ERROR'):
            following = self.send(self.create(DAY, 'financial', reason='x', expected_official_revision=self.official().id))['processing']['following']
        self.assertEqual([[str(day) for day in following[key]] for key in ('calculated', 'pending')], [['2026-02-03'], [NEXT]])

    def test_command_passes_a_failing_day(self):
        FinancialCalculation.objects.all().delete(); RecalculationObligation.objects.update(status='pending')
        self.bad = DAY; out = StringIO()
        with self.breaking, self.assertLogs('daily_ops.services.processing', 'ERROR'), self.assertRaisesMessage(CommandError, DAY):
            call_command('retry_calculations', station=self.station.id, owner=self.owner.id, limit=2, stdout=out)
        self.assertEqual(self.current_days(), [NEXT, '2026-02-03']); self.assertIn('Calculated 2 day(s); 1 still pending or failed.', out.getvalue())

    def test_outdated_replacement_passes_a_failing_day(self):
        for row in FinancialCalculation.objects.all():
            del row.payload['payload_version']; FinancialCalculation.objects.filter(pk=row.pk).update(payload=row.payload)
        self.bad = DAY; out = StringIO()
        with self.breaking, self.assertLogs('daily_ops.management.commands.retry_calculations', 'ERROR'), self.assertRaisesMessage(CommandError, DAY):
            call_command('retry_calculations', '--outdated', '--apply', station=self.station.id, owner=self.owner.id, limit=1, stdout=out)
        self.assertIn('Replaced 1 day(s); 2 open', out.getvalue())

    def current_days(self): return [str(row.trading_date) for row in FinancialCalculation.objects.filter(current=True).order_by('trading_date')]


class PreviewTests(ReviewCase):
    def test_least_figures_are_previewed(self):
        self.small(); self.cash_only('500000', '300000', extra=[{'classification': 'other', 'amount': '10'}])
        for row in FinancialCalculation.objects.filter(current=True):
            del row.payload['payload_version'], row.payload['cash']['cash_shortage_at_least']; FinancialCalculation.objects.filter(pk=row.pk).update(payload=row.payload)
        out = StringIO(); call_command('retry_calculations', '--outdated', station=self.station.id, owner=self.owner.id, stdout=out)
        self.assertIn('PMS sales short by at least: 399990.00', out.getvalue().replace('399990.0000', '399990.00')); self.assertIn('cash short by at least: None -> 199990.00', out.getvalue())
