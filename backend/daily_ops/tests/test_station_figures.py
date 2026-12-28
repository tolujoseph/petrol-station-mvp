"""Published figures against numbers worked out by hand, never through the services."""
from datetime import date
from decimal import Decimal
from uuid import uuid4

from django.test import TestCase
from daily_ops.models import FinancialCalculation, ProductPrice, ProductSettings, Station
from daily_ops.services.alerts import refresh_day
from daily_ops.tests.petrol_station import DAY, PetrolStation


class FigureCase(PetrolStation, TestCase):
    def money_is(self, value, expected):
        self.assertIsNotNone(value)
        self.assertEqual(Decimal(value), Decimal(expected))

    def alerts(self, day=DAY):
        return {(a.kind, a.subject): a for a in refresh_day(self.station, date.fromisoformat(day), self.owner).filter(active=True)}


class KnownStationTests(FigureCase):
    def test_complete_answers_give_the_hand_worked_result_without_asking_for_a_calculation(self):
        self.openings()
        submitted = self.pumps_and_tank()
        self.assertEqual(submitted['processing']['physical']['status'], 'available')
        money = self.money()
        self.assertEqual(money['processing']['financial']['status'], 'available')
        tank = self.physical()['tank_groups'][0]
        for key, expected in (('tank_movement', '5000'), ('pump_movement', '4800'), ('raw_difference', '-200'),
                              ('non_sales_consumed', '50'), ('sales_related_tank_volume', '4950'),
                              ('calibration_volume', '210.375'), ('expected_sales_volume', '5160.375'),
                              ('adjusted_shortage', '360.375')):
            with self.subTest(key=key): self.money_is(tank[key], expected)
        result = self.result()
        self.assertEqual(result['status'], 'available')
        self.assertEqual(result['incomplete'], [])
        self.assertEqual(result['station']['sales_comparison_level'], 'product')
        product = result['products'][0]
        for key, expected in (('pump_revenue', '4320000'), ('accounted_revenue', '4280000'), ('pump_shortage', '40000'),
                              ('expected_revenue', '4644337.5'), ('sales_fuel_cost', '3960000'),
                              ('non_sales_fuel_expense', '40000')):
            with self.subTest(key=key): self.money_is(product[key], expected)
        self.assertFalse(product['pump_within_tolerance'])
        # 4,320,000 - 3,960,000 = 360,000; less 30,000 spent and 40,000 of own-use fuel, once each.
        for key, expected in (('pump_gross_profit', '360000'), ('operating_expenses', '30000'), ('total_expenses', '70000'),
                              ('pump_net_profit', '290000'), ('expected_gross_profit', '684337.5'),
                              ('expected_net_profit', '614337.5'), ('pump_shortages', '40000'), ('pump_excesses', '0')):
            with self.subTest(key=key): self.money_is(result['station'][key], expected)
        for key, expected in (('expected_remaining_cash', '1970000'), ('actual_remaining_cash', '1965000'), ('cash_discrepancy', '5000')):
            with self.subTest(key=key): self.money_is(result['cash'][key], expected)
        self.assertEqual([kind for kind, _ in self.alerts() if kind == 'pump_financial'], ['pump_financial'])

    def test_unknown_fuel_and_payment_method_surface_the_shortfall_for_the_station_only(self):
        self.openings(); self.pumps_and_tank()
        self.money(fuel={'product_unknown': True}, paid='unknown')
        result = self.result()
        self.assertEqual(result['status'], 'partial')
        self.assertIsNone(result['products'][0]['accounted_revenue'])
        self.assertIsNone(result['products'][0]['pump_shortage'])
        self.assertEqual(result['station']['sales_comparison_level'], 'station')
        self.money_is(result['station']['pump_net_discrepancy'], '40000')
        self.assertNotIn('pump_shortage', result['station'])
        self.assertIsNone(result['station']['pump_shortages'])
        gaps = {row['code']: row for row in result['incomplete']}
        self.assertEqual(set(gaps), {'product', 'payment_method'})
        self.money_is(gaps['product']['amount'], '4280000')
        self.money_is(gaps['payment_method']['amount'], '30000')
        self.assertIsNone(result['cash']['expected_remaining_cash'])
        self.assertIsNone(result['cash']['cash_discrepancy'])
        alerts = self.alerts()
        self.assertEqual({key for key in alerts if key[0] in ('pump_financial', 'incomplete')},
                         {('pump_financial', 'station'), ('incomplete', 'product'), ('incomplete', 'payment_method')})
        self.assertTrue(alerts[('pump_financial', 'station')].details['net'])
        self.assertNotIn('product', alerts[('pump_financial', 'station')].details)
        attention = self.attention()
        shortfall = [item for item in attention if item['code'] == 'sales_shortfall']
        self.assertEqual(len(shortfall), 1)
        self.assertEqual((shortfall[0]['level'], shortfall[0]['net']), ('station', True))
        self.assertNotIn('product', shortfall[0])
        self.assertIn('₦40,000 less', shortfall[0]['message'])
        self.assertIn('Whole station, net of all fuels', shortfall[0]['message'])
        self.assertEqual(shortfall[0]['alert_id'], alerts[('pump_financial', 'station')].id)
        self.assertEqual({item['answer'] for item in attention if item['code'] == 'incomplete_answer'}, {'product', 'payment_method'})

    def test_naming_the_fuel_later_moves_the_shortfall_to_the_fuel_without_two_alerts(self):
        self.openings(); self.pumps_and_tank()
        self.money(fuel={'product_unknown': True})
        self.assertIn(('pump_financial', 'station'), self.alerts())
        self.as_owner()
        draft = self.create(DAY, 'financial', reason='Fuel confirmed', expected_official_revision=self.official().id)
        self.assertEqual({row['product_unknown'] for row in draft['financial_facts'] if row['classification'] == 'pos_sales'}, {True})
        draft = self.patch(draft, financial_facts=[
            {'id': row['id'], 'amount': row['amount'], **({'product_type': 'PMS'} if row['product_unknown'] else {})}
            for row in draft['financial_facts']])
        self.send(draft)
        active = {key for key in self.alerts() if key[0] == 'pump_financial'}
        self.assertEqual(active, {('pump_financial', 'PMS')})

    def test_attention_reads_in_business_language_and_in_order(self):
        self.openings()
        codes = self.codes()
        self.assertEqual(codes[:2], ['overdue_record', 'overdue_record'])
        self.pumps_and_tank(); self.money(); self.alerts()
        attention = self.attention()
        self.assertEqual([item['severity'] for item in attention],
                         sorted((item['severity'] for item in attention), key=['high', 'medium', 'low'].index))
        found = {item['code']: item for item in attention}
        self.assertEqual(set(found), {'fuel_shortage', 'delivery_shortage', 'sales_shortfall', 'cash_shortfall'})
        self.money_is(found['fuel_shortage']['litres'], '200')
        self.assertEqual(found['fuel_shortage']['tank'], self.tank.id)
        self.money_is(found['delivery_shortage']['litres'], '50')
        self.money_is(found['sales_shortfall']['amount'], '40000')
        self.assertEqual(found['sales_shortfall']['product'], 'PMS')
        self.money_is(found['cash_shortfall']['amount'], '5000')
        self.assertTrue(all('alert_id' in item for item in attention))
        self.assertIn('₦1,965,000 counted, ₦1,970,000 expected', found['cash_shortfall']['message'])
        # Another fuel's page never shows this fuel or the station's money.
        self.assertEqual(self.codes(product='AGO'), [])

    def test_day_with_only_one_record_is_never_silent(self):
        self.openings(); self.pumps_and_tank()
        self.assertIn('overdue_record', self.codes())
        self.assertIn('overdue_record', self.codes('2026-02-02'))

    def test_day_without_differences_has_nothing_to_attend_to(self):
        self.openings(tank='1000', first='0', second='0')
        self.pumps_and_tank(tank='900', first='60', second='40', confirmed_none=['deliveries'])
        self.cash_only('90000', '90000')
        self.assertEqual(self.attention(), [])


class PriceChangeTests(FigureCase):
    def setUp(self):
        super().setUp()
        self.openings(); self.pumps_and_tank(); self.money()

    def test_later_price_change_is_flagged_and_does_not_replace_the_original_result(self):
        original = self.result()
        self.assertEqual(self.alerts().get(('price_change', 'PMS')), None)
        changed = self.change_price('880', reason='Board price was wrong')
        self.assertEqual([str(day) for day in changed['recalculation']['calculated']], [DAY])
        self.assertEqual(changed['recalculation']['pending'], [])
        result = self.result()
        self.assertNotEqual(result['id'], original['id'])
        self.money_is(result['products'][0]['pump_revenue'], '4224000')
        self.money_is(result['products'][0]['pump_shortage'], '-56000')
        history = self.as_owner() or self.result(history='true')
        earlier = next(row for row in history if row['id'] == original['id'])
        self.assertFalse(earlier['current'])
        self.money_is(FinancialCalculation.objects.get(pk=original['id']).payload['products'][0]['pump_shortage'], '40000')
        change, = result['price_changes_after_submission']
        self.money_is(change['old_price'], '900'); self.money_is(change['new_price'], '880')
        self.assertEqual((change['changed_by'], change['reason']), (self.owner.id, 'Board price was wrong'))
        self.money_is(change['at_old_price']['pump_shortage'], '40000')
        self.money_is(change['at_new_price']['pump_shortage'], '-56000')
        alert = self.alerts()[('price_change', 'PMS')]
        self.money_is(alert.details['at_old_price']['pump_shortage'], '40000')
        item, = [item for item in self.attention() if item['code'] == 'price_change']
        self.assertEqual((item['severity'], item['alert_id']), ('high', alert.id))
        for text in ('from ₦900 to ₦880', 'Board price was wrong', '₦40,000 short at the old price', '₦56,000 over at the new price'):
            self.assertIn(text, item['message'])

    def test_price_alert_survives_recalculation_and_closes_only_on_review(self):
        self.change_price('880')
        alert = self.alerts()[('price_change', 'PMS')]
        self.as_owner()
        self.assertEqual(self.api.post('/api/station/recalculate/', {'start': DAY, 'end': DAY}, format='json').status_code, 200)
        self.assertIn(('price_change', 'PMS'), self.alerts())
        # A correction to the money does not hide it either.
        draft = self.create(DAY, 'financial', reason='Checked', expected_official_revision=self.official().id)
        self.send(draft)
        self.assertIn(('price_change', 'PMS'), self.alerts())
        reviewed = self.api.post(f'/api/station/alerts/{alert.id}/review/',
                                 {'action': 'acknowledge', 'reason': 'Confirmed with the manager', 'idempotency_key': str(uuid4())}, format='json')
        self.assertEqual(reviewed.status_code, 201, reviewed.data)
        self.assertNotIn(('price_change', 'PMS'), self.alerts())
        self.assertNotIn('price_change', self.codes())
        # A newer change needs its own review.
        self.change_price('870')
        again = self.alerts()[('price_change', 'PMS')]
        self.assertEqual((again.id, again.review_status, again.generation), (alert.id, 'unreviewed', 2))
        self.money_is(again.details['old_price'], '900'); self.money_is(again.details['new_price'], '870')

    def test_change_that_was_put_back_is_still_reported(self):
        self.change_price('880'); self.change_price('900')
        self.money_is(self.result()['products'][0]['pump_shortage'], '40000')
        alert = self.alerts()[('price_change', 'PMS')]
        self.assertEqual(len(self.result()['price_changes_after_submission'][0]['changes']), 2)
        self.assertIn('put back to ₦900', [i for i in self.attention() if i['code'] == 'price_change'][0]['message'])
        self.assertTrue(alert.active)

    def test_price_set_for_a_later_day_or_same_amount_is_not_a_change_to_this_day(self):
        self.change_price('950', effective='2026-02-02')
        self.change_price('900', effective='2026-01-15')
        self.assertEqual(self.result()['price_changes_after_submission'], [])
        self.assertNotIn(('price_change', 'PMS'), self.alerts())

    def test_price_alert_kind_can_be_listed_and_unreviewed_manager_cannot_close_it(self):
        self.change_price('880'); alert = self.alerts()[('price_change', 'PMS')]
        self.assertEqual(self.api.post(f'/api/station/alerts/{alert.id}/review/', {'action': 'acknowledge', 'reason': 'x', 'idempotency_key': str(uuid4())}, format='json').status_code, 404)
        self.as_owner()
        self.assertEqual(self.api.get('/api/station/alerts/', {'kind': 'price_change'}).data['results'][0]['id'], alert.id)
        self.assertEqual(self.api.get('/api/station/alerts/', {'kind': 'incomplete'}).status_code, 200)


class LegacyPriceTests(FigureCase):
    def test_price_replaced_through_the_legacy_settings_route_is_also_reported(self):
        self.station.operational_cutover = None; self.station.save(update_fields=['operational_cutover'])
        ProductPrice.objects.all().delete()
        ProductSettings.objects.create(station=self.station, product_type='PMS', selling_price=900, landing_cost=800, effective_from='2026-01-01')
        self.openings(); self.pumps_and_tank(); self.money()
        self.money_is(self.result()['products'][0]['pump_shortage'], '40000')
        self.as_owner()
        saved = self.api.post('/api/station/settings/products/', {'product_type': 'PMS', 'selling_price': '880', 'landing_cost': '800', 'effective_from': DAY}, format='json')
        self.assertEqual(saved.status_code, 201, saved.data)
        change, = self.result()['price_changes_after_submission']
        self.money_is(change['old_price'], '900'); self.money_is(change['new_price'], '880')
        self.money_is(self.result()['products'][0]['pump_shortage'], '-56000')


class SeparateFuelTests(FigureCase):
    def test_shortage_in_one_fuel_is_never_hidden_by_excess_in_another(self):
        from daily_ops.models import EquipmentSnapshot, Nozzle, ProductPrice, ProductReconciliationSettings, Pump, PumpTankMapping, Tank, VerifiedOpening
        tank = Tank.objects.create(station=self.station, label='Diesel', product_type='AGO')
        pump = Pump.objects.create(station=self.station, label='D', product_type='AGO')
        nozzle = Nozzle.objects.create(pump=pump, label='D1')
        PumpTankMapping.objects.create(pump=pump, tank=tank, effective_from='2026-01-01', recorded_by=self.owner)
        EquipmentSnapshot.objects.update(nozzle_ids=[self.nozzle.id, self.second.id, nozzle.id], tank_ids=[self.tank.id, tank.id])
        ProductReconciliationSettings.objects.create(station=self.station, product_type='AGO', effective_from='2026-01-01', created_by=self.owner)
        for kind, amount in (('selling', 1000), ('landing', 900)):
            ProductPrice.objects.create(station=self.station, product_type='AGO', kind=kind, amount=amount, effective_from='2026-01-01', created_by=self.owner)
        self.openings(tank='1000', first='0', second='0')
        VerifiedOpening.objects.create(trading_date=DAY, reading='500', verified_by=self.owner, tank=tank)
        VerifiedOpening.objects.create(trading_date=DAY, reading='0', verified_by=self.owner, nozzle=nozzle)
        rev = self.patch(self.create(), confirmed_none=['deliveries'], readings=[
            {'tank': self.tank.id, 'closing': '900'}, {'nozzle': self.nozzle.id, 'closing': '60'}, {'nozzle': self.second.id, 'closing': '40'},
            {'tank': tank.id, 'closing': '400'}, {'nozzle': nozzle.id, 'closing': '100'}])
        for row in rev['readings']: self.upload(rev, row['id'])
        self.send(rev)
        # Petrol 100 L x 900 = 90,000 against 70,000; diesel 100 L x 1,000 = 100,000 against 120,000.
        self.money(facts=[{'classification': 'gross_cash_sales', 'amount': '70000', 'product_type': 'PMS'},
                          {'classification': 'gross_cash_sales', 'amount': '120000', 'product_type': 'AGO'},
                          {'classification': 'actual_remaining_cash', 'amount': '190000'}],
                   none=['pos_sales', 'sales_transfer', 'credit_sales', 'expense'])
        station = self.result()['station']
        self.money_is(station['pump_shortages'], '20000'); self.money_is(station['pump_excesses'], '20000')
        self.money_is(station['pump_net_discrepancy'], '0'); self.assertTrue(station['pump_anomaly'])
        alerts = {key for key in self.alerts() if key[0] == 'pump_financial'}
        self.assertEqual(alerts, {('pump_financial', 'PMS'), ('pump_financial', 'AGO')})
        found = {(item['code'], item.get('product')) for item in self.attention()}
        self.assertLessEqual({('sales_shortfall', 'PMS'), ('sales_excess', 'AGO')}, found)


class SpecificationExampleTests(FigureCase):
    def small_day(self, tank='897', sold='100', cash=None):
        self.openings(tank='1000', first='0', second='0')
        self.pumps_and_tank(tank=tank, first=sold, second='0', confirmed_none=['deliveries'])
        if cash is not None: self.cash_only(cash, cash)

    def test_three_litres_missing_from_the_tank(self):
        self.small_day()
        self.money_is(self.physical()['tank_groups'][0]['raw_difference'], '-3')
        item, = [item for item in self.attention() if item['code'] == 'fuel_shortage']
        self.money_is(item['litres'], '3')

    def test_one_litre_is_allowed_and_a_hundredth_more_is_not(self):
        self.small_day(tank='899')
        self.as_owner()
        for tank, difference, within in (('899', '-1', True), ('898.99', '-1.01', False), ('901', '1', True), ('901.01', '1.01', False)):
            with self.subTest(tank=tank):
                if tank != '899':
                    draft = self.create(DAY, reason='Dip again', expected_official_revision=self.official(stage='operational').id)
                    draft = self.patch(draft, confirmed_none=['deliveries'], readings=[
                        {'tank': self.tank.id, 'closing': tank}, {'nozzle': self.nozzle.id, 'closing': '100'}, {'nozzle': self.second.id, 'closing': '0'}])
                    for row in draft['readings']: self.upload(draft, row['id'])
                    self.send(draft)
                group = self.physical()['tank_groups'][0]
                self.money_is(group['raw_difference'], difference)
                self.assertIs(group['raw_within_tolerance'], within)
                self.assertEqual(('raw_physical', str(self.tank.id)) in self.alerts(), not within)

    def test_one_thousand_naira_is_allowed_and_a_kobo_more_is_not(self):
        # 100 L x 900 = 90,000.
        self.small_day(tank='900', cash='89000')
        for amount, difference, within in ((None, '1000', True), ('88999.99', '1000.01', False), ('91000', '-1000', True), ('91000.01', '-1000.01', False)):
            with self.subTest(difference=difference):
                if amount:
                    self.as_owner()
                    draft = self.create(DAY, 'financial', reason='Count again', expected_official_revision=self.official().id)
                    self.send(self.patch(draft, financial_facts=[{'id': row['id'], 'amount': amount} for row in draft['financial_facts']]))
                    self.as_manager()
                row = self.result()['products'][0]
                self.money_is(row['pump_shortage'], difference)
                self.assertIs(row['pump_within_tolerance'], within)
                self.assertEqual(('pump_financial', 'PMS') in self.alerts(), not within)

    def test_repayments_and_deposits_are_not_sales(self):
        self.money(facts=[{'classification': 'gross_cash_sales', 'amount': '50000', 'product_type': 'PMS'},
                          {'classification': 'pos_sales', 'amount': '30000', 'product_type': 'PMS'},
                          {'classification': 'sales_transfer', 'amount': '10000', 'product_type': 'PMS'},
                          {'classification': 'credit_sales', 'amount': '10000', 'product_type': 'PMS'},
                          {'classification': 'repayment', 'amount': '5000'}, {'classification': 'deposit', 'amount': '40000'},
                          {'classification': 'actual_remaining_cash', 'amount': '50000'}], none=['expense'])
        result = self.result()
        self.money_is(result['station']['accounted_revenue'], '100000')
        self.money_is(result['cash']['expected_remaining_cash'], '50000')
        self.money_is(result['cash']['other_cash_movements']['repayment'], '5000')
        self.money_is(result['cash']['other_cash_movements']['deposit'], '40000')

    def test_only_cash_expenses_reduce_the_cash_expected(self):
        self.cash_only('50000', '45000', none=['pos_sales', 'sales_transfer', 'credit_sales'],
                       extra=[{'classification': 'expense', 'amount': '4000', 'payment_method': 'cash'},
                              {'classification': 'expense', 'amount': '2000', 'payment_method': 'pos'}])
        result = self.result()
        self.money_is(result['cash']['expected_remaining_cash'], '46000')
        self.money_is(result['cash']['cash_discrepancy'], '1000')
        self.money_is(result['station']['operating_expenses'], '6000')
        item, = [item for item in self.attention() if item['code'] == 'cash_shortfall']
        self.money_is(item['amount'], '1000')

    def test_cash_spent_beyond_sales_is_shown_and_is_not_a_negative_deposit(self):
        self.cash_only('1000', '0', none=['pos_sales', 'sales_transfer', 'credit_sales'],
                       extra=[{'classification': 'expense', 'amount': '4000', 'payment_method': 'cash'}])
        cash = self.result()['cash']
        self.money_is(cash['expected_remaining_cash'], '-3000')
        self.assertIsNone(cash['expected_bank_deposit'])
        self.assertIn('negative_expected_cash', self.codes())
        self.station.operational_cutover = None; self.station.save(update_fields=['operational_cutover'])
        self.as_owner()
        bank = self.api.get(f'/api/trading-days/{DAY}/bank-reconciliation/').data
        self.assertIsNone(bank['expected_deposit'])

    def test_zero_is_an_answer_and_missing_is_not(self):
        self.cash_only('0', '0')
        result = self.result()
        self.money_is(result['cash']['gross_cash_sales'], '0'); self.money_is(result['cash']['cash_discrepancy'], '0')
        self.money_is(result['station']['accounted_revenue'], '0')
        self.assertEqual(result['incomplete'], [])
        self.official().financial_facts.filter(classification='actual_remaining_cash').delete()
        FinancialCalculation.objects.all().delete()
        result = self.api.post(f'/api/trading-days/{DAY}/financial-reconciliation/').data
        self.assertIsNone(result['cash']['actual_remaining_cash']); self.assertIsNone(result['cash']['cash_discrepancy'])
        self.assertEqual([row['category'] for row in result['incomplete']], ['actual_remaining_cash'])


class PilotMonthClosureTests(FigureCase):
    def test_pilot_station_cannot_close_a_month(self):
        self.as_owner()
        url = '/api/station/accounting-months/2026-02/'
        self.assertTrue(self.api.get(url).data['closure_disabled'])
        body = {'action': 'close', 'reason': 'Try', 'allow_incomplete': True, 'idempotency_key': str(uuid4())}
        self.assertEqual(self.api.post(url, body, format='json').status_code, 400)
        self.assertFalse(self.api.get(url).data['closed'])
        self.assertTrue(Station.objects.get(pk=self.station.id).operational_cutover)
