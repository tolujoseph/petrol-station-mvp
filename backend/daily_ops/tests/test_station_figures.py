"""Published figures against numbers worked out by hand, never through the services."""
from datetime import date, datetime
from decimal import Decimal
from io import StringIO
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.core.management import CommandError, call_command
from django.db import transaction
from django.test import TestCase
from django.utils import timezone
from daily_ops.models import (AccountingMonthEvent, EquipmentSnapshot, FinancialCalculation, FinancialFieldVersion, PhysicalCalculation, ProductPrice, ProductReconciliationSettings,
                              ProductSettings, RecalculationObligation, StageMovement, Station)
from daily_ops.services.alerts import refresh_day
from daily_ops.tests.petrol_station import DAY, PetrolStation


class FigureCase(PetrolStation, TestCase):
    TANK_CAPACITY = None

    def setUp(self):
        super().setUp()
        if self.TANK_CAPACITY: EquipmentSnapshot.objects.update(tank_capacities={str(self.tank.id): self.TANK_CAPACITY})

    def money_is(self, value, expected):
        self.assertIsNotNone(value)
        self.assertEqual(Decimal(value), Decimal(expected))

    def alerts(self, day=DAY):
        return {(a.kind, a.subject): a for a in refresh_day(self.station, date.fromisoformat(day), self.owner).filter(active=True)}


class KnownStationTests(FigureCase):
    TANK_CAPACITY = '33000'
    def test_complete_answers_give_the_hand_worked_result_without_asking_for_a_calculation(self):
        self.openings()
        submitted = self.pumps_and_tank()
        self.assertEqual(submitted['processing']['physical']['status'], 'available')
        money = self.money()
        self.assertEqual(money['processing']['financial']['status'], 'available')
        tank = self.physical()['tank_groups'][0]
        for key, expected in (('tank_movement', '5000'), ('pump_movement', '4800'), ('raw_difference', '-150'),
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

    def test_unknown_fuel_and_payment_method_give_only_the_least_shortfall_for_the_fuel(self):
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
                         {('pump_financial', 'PMS'), ('incomplete', 'product'), ('incomplete', 'payment_method')})
        # Only petrol is sold here: 4,320,000 pumped less every one of the 4,280,000 recorded.
        self.assertTrue(alerts[('pump_financial', 'PMS')].details['at_least'])
        self.money_is(alerts[('pump_financial', 'PMS')].details['difference'], '40000')
        attention = self.attention()
        shortfall = [item for item in attention if item['code'] == 'sales_shortfall']
        self.assertEqual(len(shortfall), 1)
        self.assertEqual((shortfall[0]['product'], shortfall[0]['at_least']), ('PMS', True))
        self.assertIn('at least ₦40,000 less', shortfall[0]['message'])
        # The station's net is the same naira, so it is not told a second time.
        self.assertNotIn('Whole station', shortfall[0]['message'])
        self.assertEqual(shortfall[0]['alert_id'], alerts[('pump_financial', 'PMS')].id)
        self.assertEqual({item['answer'] for item in attention if item['code'] == 'incomplete_answer'}, {'product', 'payment_method'})

    def test_naming_the_fuel_later_moves_the_shortfall_to_the_fuel_without_two_alerts(self):
        self.openings(); self.pumps_and_tank()
        self.money(fuel={'product_unknown': True})
        self.assertTrue(self.alerts()[('pump_financial', 'PMS')].details['at_least'])
        self.as_owner()
        draft = self.create(DAY, 'financial', reason='Fuel confirmed', expected_official_revision=self.official().id)
        self.assertEqual({row['product_unknown'] for row in draft['financial_facts'] if row['classification'] == 'pos_sales'}, {True})
        draft = self.patch(draft, financial_facts=[
            {'id': row['id'], 'amount': row['amount'], **({'product_type': 'PMS'} if row['product_unknown'] else {})}
            for row in draft['financial_facts']])
        self.send(draft)
        active = {key for key in self.alerts() if key[0] == 'pump_financial'}
        self.assertEqual(active, {('pump_financial', 'PMS')})
        self.assertNotIn('at_least', self.alerts()[('pump_financial', 'PMS')].details)

    def test_attention_reads_in_business_language_and_in_order(self):
        self.openings()
        codes = self.codes()
        self.assertEqual(codes[:2], ['overdue_record', 'overdue_record'])
        self.pumps_and_tank(); self.money(); self.alerts()
        attention = self.attention()
        self.assertEqual([item['severity'] for item in attention],
                         sorted((item['severity'] for item in attention), key=['high', 'medium', 'low'].index))
        found = {item['code']: item for item in attention}
        self.assertEqual(set(found), {'fuel_shortage', 'delivery_shortage', 'sales_shortfall', 'cash_shortfall', 'fuel_movement', 'expenses'})
        for code in ('fuel_movement', 'expenses'): self.assertNotIn('alert_id', found.pop(code))
        self.money_is(found['fuel_shortage']['litres'], '150')
        self.assertEqual(found['fuel_shortage']['message'], 'T: 150 L left the tank and is not explained by pump sales or recorded own use.')
        self.assertEqual(found['fuel_shortage']['tank'], self.tank.id)
        self.money_is(found['delivery_shortage']['litres'], '50')
        self.money_is(found['sales_shortfall']['amount'], '40000')
        self.assertEqual(found['sales_shortfall']['product'], 'PMS')
        self.money_is(found['cash_shortfall']['amount'], '5000')
        self.assertTrue(all('alert_id' in item for item in found.values()))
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

    def test_manager_cannot_change_a_price_once_the_money_record_is_sent(self):
        from unittest.mock import patch
        from datetime import datetime, timezone as zone
        body = {'product_type': 'PMS', 'kind': 'selling', 'amount': '850', 'effective_from': DAY}
        with patch('daily_ops.api.foundation.timezone.localdate', return_value=datetime(2026, 2, 1, tzinfo=zone.utc).date()):
            refused = self.api.post('/api/station/prices/', body, format='json')
            self.assertEqual(refused.status_code, 400); self.assertIn('Only the owner', str(refused.data['detail']))
            self.as_owner()
            self.assertEqual(self.api.post('/api/station/prices/', {**body, 'reason': 'Board was wrong'}, format='json').status_code, 201)

    def test_manager_cannot_read_expected_sales(self):
        self.as_manager(); base = f'/api/trading-days/{DAY}/'
        self.assertEqual(self.api.get(base + 'financial-reconciliation/').status_code, 404)
        self.assertEqual(set(self.api.post(base + 'financial-reconciliation/').data), {'id', 'trading_date', 'status'})
        for path in (base + 'physical/', base + 'physical/?history=true', '/api/station/inventory/'):
            with self.subTest(path):
                answer = self.api.get(path); self.assertEqual(answer.status_code, 200)
                self.assertNotIn('expected_sales_volume', str(answer.data)); self.assertNotIn('revenue', str(answer.data))
        self.assertIn('expected_sales_volume', str(self.physical()))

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
        from daily_ops.models import EquipmentSnapshot, Nozzle, Pump, PumpTankMapping, Tank, VerifiedOpening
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
                          {'classification': 'credit_sales', 'amount': '10000', 'product_type': 'PMS', 'recipient': 'Ade Farms'},
                          {'classification': 'repayment', 'amount': '5000'}, {'classification': 'deposit', 'amount': '40000'},
                          {'classification': 'actual_remaining_cash', 'amount': '50000'}], none=['expense'])
        result = self.result()
        self.money_is(result['station']['accounted_revenue'], '100000')
        self.money_is(result['cash']['expected_remaining_cash'], '50000')
        self.money_is(result['cash']['other_cash_movements']['repayment'], '5000')
        self.money_is(result['cash']['other_cash_movements']['deposit'], '40000')

    def test_only_cash_expenses_reduce_the_cash_expected(self):
        self.cash_only('50000', '45000', none=['pos_sales', 'sales_transfer', 'credit_sales'],
                       extra=[{'classification': 'expense', 'amount': '4000', 'payment_method': 'cash', 'description': 'Repairs'},
                              {'classification': 'expense', 'amount': '2000', 'payment_method': 'pos', 'description': 'Fuses'}])
        result = self.result()
        self.money_is(result['cash']['expected_remaining_cash'], '46000')
        self.money_is(result['cash']['cash_discrepancy'], '1000')
        self.money_is(result['station']['operating_expenses'], '6000')
        item, = [item for item in self.attention() if item['code'] == 'cash_shortfall']
        self.money_is(item['amount'], '1000')

    def test_cash_spent_beyond_sales_is_shown_and_is_not_a_negative_deposit(self):
        self.cash_only('1000', '0', none=['pos_sales', 'sales_transfer', 'credit_sales'],
                       extra=[{'classification': 'expense', 'amount': '4000', 'payment_method': 'cash', 'description': 'Repairs'}])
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
        self.api.post(f'/api/trading-days/{DAY}/financial-reconciliation/'); result = self.result()
        self.assertIsNone(result['cash']['actual_remaining_cash']); self.assertIsNone(result['cash']['cash_discrepancy'])
        self.assertEqual([row['category'] for row in result['incomplete']], ['actual_remaining_cash'])


class RawDifferenceTests(FigureCase):
    def tank_day(self, closing, first, moves=(), openings=('6000', '0')):
        self.openings(tank=openings[0], first=openings[1], second='0')
        self.pumps_and_tank(tank=closing, first=first, second='0', confirmed_none=['deliveries'],
                            movements=[{'tank': self.tank.id, 'kind': kind, 'quantity': quantity, 'through_nozzle': metered, 'description': 'Hose test'} for kind, quantity, metered in moves])
        return self.physical()

    def test_each_movement_leaves_each_side_once(self):
        # closing from 6,000; pump; movements; chargeable; sales-related; difference
        cases = {
            'generator through a nozzle': ('1000', '5000', [('generator', '50', True)], '4950', '4950', '0'),
            'returned through a nozzle': ('5100', '1000', [('return', '100', True)], '900', '900', '0'),
            'nothing recorded': ('5897', '100', [], '100', '103', '-3'),
            'straight from the tank': ('1000', '4800', [('generator', '50', False)], '4800', '4950', '-150'),
            'both ways and a return': ('5000', '1050', [('vehicle', '30', True), ('generator', '20', False), ('return', '60', True)], '960', '950', '10'),
        }
        for name, (closing, pump, moves, chargeable, sales, difference) in cases.items():
            with self.subTest(name), transaction.atomic():
                result = self.tank_day(closing, pump, moves)
                tank = result['tank_groups'][0]
                self.assertEqual(result['raw_difference_basis'], 'chargeable_minus_sales_related')
                self.money_is(tank['chargeable_pump_volume'], chargeable); self.money_is(tank['sales_related_tank_volume'], sales)
                self.money_is(tank['raw_difference'], difference)
                self.money_is(tank['pump_movement'], pump); self.money_is(tank['tank_movement'], str(6000 - int(closing)))
                transaction.set_rollback(True)

    def test_missing_calibration_setting_does_not_hide_the_raw_difference(self):
        ProductReconciliationSettings.objects.all().delete()
        result = self.tank_day('1000', '4800', [('generator', '50', False)])
        tank = result['tank_groups'][0]
        self.assertEqual(result['status'], 'incomplete'); self.assertIsNone(tank['adjusted_shortage'])
        self.money_is(tank['raw_difference'], '-150'); self.assertIs(tank['raw_within_tolerance'], False)
        self.money_is(result['station_totals']['raw_shortages'], '150')
        self.assertIn(('raw_physical', str(self.tank.id)), self.alerts())

    def test_a_side_that_cannot_be_established_leaves_what_is_still_certain(self):
        # The entry is added to a saved record. Litres certainly missing; litres certainly for sale; claimed against moved.
        for name, closing, pump, move, short, sold, exceeding in (
                ('return not tied to a pump', '5100', '1000', ('return', '100', False), None, '900', []),
                ('return above the meter', '5000', '50', ('return', '100', True), '950', '0', [('meter', '100.00', '50.00')]),
                ('own use above depletion', '5950', '100', ('generator', '80', False), None, '100', [('tank', '80.00', '50.00')])):
            with self.subTest(name), transaction.atomic():
                self.tank_day(closing, pump)
                StageMovement.objects.create(revision=self.official(stage='operational'), tank=self.tank, kind=move[0], quantity=move[1], through_nozzle=move[2])
                for model in (FinancialCalculation, PhysicalCalculation): model.objects.all().delete()
                result = self.api.post(f'/api/trading-days/{DAY}/physical/').data
                tank, product = result['tank_groups'][0], result['products'][0]
                self.assertIsNone(tank['raw_difference']); self.assertIsNone(tank['raw_within_tolerance'])
                if short is None: self.assertIsNone(tank['raw_shortage_at_least'])
                else: self.money_is(tank['raw_shortage_at_least'], short)
                self.money_is(product['chargeable_pump_volume'] or product['chargeable_pump_volume_at_least'], sold)
                self.assertEqual([(row['basis'], row['claimed'], row['moved']) for row in tank['movements_exceeding_fuel']], exceeding)
                transaction.set_rollback(True)


class EarlierBasisTests(FigureCase):
    def setUp(self):
        super().setUp()
        self.openings(); self.pumps_and_tank(); self.money()
        self.pumps_and_tank('2026-02-02', '24850', '3700', '2700')
        # As stored before the correction: 4,800 pumped - 5,000 out of the tank = -200.
        for row in PhysicalCalculation.objects.all():
            payload = row.payload; del payload['raw_difference_basis'], payload['payload_version']
            if row.trading_date.isoformat() == DAY:
                payload['tank_groups'][0]['raw_difference'] = '-200.00'
                payload['products'][0]['raw_shortages'] = payload['station_totals']['raw_shortages'] = '200.00'
            PhysicalCalculation.objects.filter(pk=row.pk).update(payload=payload)

    def command(self, *flags):
        out = StringIO()
        call_command('retry_calculations', *flags, station=self.station.id, owner=self.owner.id, stdout=out)
        return out.getvalue()

    def state(self):
        return (list(PhysicalCalculation.objects.order_by('id').values_list('id', 'current', 'payload')),
                list(FinancialCalculation.objects.order_by('id').values_list('id', 'current')))

    def test_earlier_figures_are_marked_and_kept_out_of_totals(self):
        items = {item['code']: item for item in self.attention()}
        self.assertNotIn('fuel_shortage', items)
        self.assertIn('200 L short', items['calculation_outdated']['message'])
        # The second day has no own use, so its fuel figure still stands, but it predates the current checks.
        later, = [item for item in self.attention('2026-02-02') if item['code'] == 'calculation_outdated']
        self.assertNotIn('own use', later['message']); self.assertNotIn('tank', later)
        self.as_owner()
        report = self.api.get('/api/station/reports/periods/', {'start': DAY, 'end': DAY}).data['results'][0]['metrics']
        self.assertIsNone(report['physical.raw_shortages']['known_subtotal'])
        self.money_is(report['physical.tank_movement']['total'], '5000')

    def test_preview_writes_nothing_then_apply_replaces_once_and_keeps_history(self):
        before, old, money = self.state(), PhysicalCalculation.objects.get(trading_date=DAY), self.result()
        preview = self.command('--outdated')
        self.assertIn(f'{DAY}: would replace; tank {self.tank.id}: -200.00 -> -150.00', preview)
        self.assertIn('Would replace 2 day(s)', preview)
        self.assertEqual(self.state(), before)
        self.assertIn('Replaced 2 day(s); 0 open and 0 closed', self.command('--outdated', '--apply'))
        self.money_is(self.physical()['tank_groups'][0]['raw_difference'], '-150')
        old.refresh_from_db()
        self.assertFalse(old.current); self.assertEqual(old.payload['tank_groups'][0]['raw_difference'], '-200.00')
        self.assertNotIn('raw_difference_basis', old.payload)
        self.assertEqual(self.result()['products'], money['products']); self.assertEqual(self.result()['cash'], money['cash'])
        self.assertEqual(PhysicalCalculation.objects.filter(current=True).count(), 2)
        self.assertFalse(RecalculationObligation.objects.filter(status__in=('pending', 'failed')).exists())
        after = self.state()
        self.assertIn('Replaced 0 day(s)', self.command('--outdated', '--apply'))
        self.assertEqual(self.state(), after)

    def test_limit_leaves_later_days_current_and_a_later_run_finishes(self):
        self.assertIn('Replaced 1 day(s); 1 open', self.command('--outdated', '--apply', '--limit=1'))
        self.assertEqual(PhysicalCalculation.objects.filter(current=True).count(), 2)
        self.assertEqual(FinancialCalculation.objects.filter(current=True).count(), 2)
        self.assertIn('Replaced 1 day(s); 0 open', self.command('--outdated', '--apply'))

    def test_failure_and_closed_month_keep_the_earlier_result(self):
        before = self.state()
        with patch('daily_ops.services.processing.financial_day', side_effect=RuntimeError('broken')), \
                self.assertLogs('daily_ops.management.commands.retry_calculations', 'ERROR'), self.assertRaisesMessage(CommandError, DAY):
            self.command('--outdated', '--apply')
        self.assertEqual(self.state(), before)
        AccountingMonthEvent.objects.create(station=self.station, month=DAY, action='close', actor=self.owner, reason='x', request_key=uuid4(), fingerprint='x', conditions={})
        self.assertIn(f'{DAY}: not changed; the accounting month is closed.', self.command('--outdated', '--apply'))
        self.assertEqual(self.state(), before)
        with self.assertRaises(CommandError):
            self.command('--apply')


class ManagerPriceTests(FigureCase):
    def price(self, amount, user=None, day=DAY):
        previous = ProductPrice.objects.filter(kind='selling', effective_from=day, is_current=True).first()
        ProductPrice.objects.filter(pk=previous.pk if previous else None).update(is_current=False)
        return ProductPrice.objects.create(station=self.station, product_type='PMS', kind='selling', amount=amount, effective_from=day,
                                           created_by=user or self.manager, supersedes=previous)

    def entries(self, day=DAY, **params):
        return [item for item in self.attention(day, **params) if item['code'] == 'price_set_by_manager']

    def test_price_lowered_just_before_submission_is_told_to_the_owner(self):
        self.openings(); self.pumps_and_tank()
        row = self.price('880'); self.money()
        item, = self.entries()
        self.money_is(item['old_price'], '900'); self.money_is(item['new_price'], '880')
        self.assertEqual((item['severity'], item['product'], item['changed_by']), ('medium', 'PMS', self.manager.id))
        # 4,800 L x 900 and x 880.
        self.money_is(item['pump_revenue_at_old_price'], '4320000'); self.money_is(item['pump_revenue_at_new_price'], '4224000')
        self.assertEqual(datetime.fromisoformat(item['changed_at']), row.created_at)
        self.assertIn('changed from ₦900 to ₦880 by manager on ', item['message'])
        self.assertIn('before the sales record was submitted', item['message'])
        self.assertNotIn('alert_id', item)
        self.assertNotIn('price_change', self.codes()); self.assertNotIn(('price_change', 'PMS'), self.alerts())
        self.assertEqual(self.entries(product='AGO'), []); self.assertEqual(self.entries('2026-02-02'), [])

    def test_a_change_is_reported_once_as_one_kind_or_the_other(self):
        self.openings(); self.pumps_and_tank()
        self.price('890'); self.money(); self.change_price('880', effective=DAY)
        item, = self.entries()
        self.money_is(item['new_price'], '890')
        self.assertEqual(self.codes().count('price_change'), 1)
        change, = self.result()['price_changes_after_submission']
        self.money_is(change['old_price'], '890')

    def test_every_change_is_listed_but_not_owner_or_unchanged_prices(self):
        self.price('900'); self.assertEqual(self.entries(), [])
        self.price('950'); self.price('920', self.owner); self.price('900')
        self.assertEqual([(item['old_price'], item['new_price']) for item in self.entries()], [('900.00', '950.00'), ('920.00', '900.00')])
        # An information entry never stands in for the records still missing.
        self.assertIn('overdue_record', self.codes())

    def test_price_set_through_the_manager_route_before_any_record(self):
        today = timezone.localdate(timezone=ZoneInfo('Africa/Lagos')).isoformat()
        response = self.api.post('/api/station/prices/', {'product_type': 'PMS', 'kind': 'selling', 'amount': '880', 'effective_from': today}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        item, = self.entries(today)
        self.money_is(item['old_price'], '900')
        self.assertNotIn('before the sales record', item['message'])


class PilotMonthClosureTests(FigureCase):
    def test_pilot_station_cannot_close_a_month(self):
        self.as_owner()
        url = '/api/station/accounting-months/2026-02/'
        self.assertTrue(self.api.get(url).data['closure_disabled'])
        body = {'action': 'close', 'reason': 'Try', 'allow_incomplete': True, 'idempotency_key': str(uuid4())}
        self.assertEqual(self.api.post(url, body, format='json').status_code, 400)
        self.assertFalse(self.api.get(url).data['closed'])
        self.assertTrue(Station.objects.get(pk=self.station.id).operational_cutover)


class BlankLineTests(FigureCase):
    TANK_CAPACITY = '33000'
    def setUp(self):
        super().setUp()
        ProductReconciliationSettings.objects.update(calibration_rate=0)  # So 100 L pumped and 100 L gone agree on every measure.
        self.openings(tank='1000', first='0', second='0')
        self.pumps_and_tank(tank='900', first='60', second='40', confirmed_none=['deliveries'])

    def line(self, name, kind='pos_sales', since='2026-01-01', **fields):
        return FinancialFieldVersion.objects.create(station=self.station, name=name, classification=kind, effective_from=since, created_by=self.owner, **fields)

    def record(self, *rows, none=('sales_transfer', 'credit_sales', 'expense')):
        # 100 L x 900 = 90,000, all accounted for.
        return self.money(facts=[{'classification': 'gross_cash_sales', 'amount': '50000', 'product_type': 'PMS'},
                                 {'classification': 'actual_remaining_cash', 'amount': '50000'}, *rows], none=none)

    def pos(self, line, amount='40000', **fuel):
        return {'field_version': line.id, 'amount': amount, **(fuel or ({'product_type': 'PMS'} if amount != '0' else {}))}

    def blanks(self, day=DAY):
        return [row for row in self.result(day)['incomplete'] if row['code'] == 'blank_line']

    def test_blank_line_prompts_without_changing_the_result(self):
        moniepoint, zenith = self.line('Moniepoint POS'), self.line('Zenith POS')
        self.record(self.pos(moniepoint))
        result = self.result()
        self.assertEqual(result['incomplete'], [{
            'code': 'blank_line', 'category': 'pos_sales', 'message': 'Zenith POS (POS sales) was left blank. Enter 0 if there was none.',
            'amount': None, 'fact_ids': [], 'field_version': zenith.id, 'field_name': 'Zenith POS', 'added_later': False}])
        self.assertEqual((result['status'], result['reasons']), ('available', []))
        self.money_is(result['station']['accounted_revenue'], '90000'); self.money_is(result['products'][0]['pump_shortage'], '0')
        self.money_is(result['cash']['cash_discrepancy'], '0')
        self.assertEqual(self.alerts(), {})
        self.assertEqual(self.attention(), [{'code': 'blank_line', 'severity': 'medium', 'category': 'pos_sales', 'lines': ['Zenith POS'],
                                            'message': 'Zenith POS (POS sales) was left blank. Enter 0 if there was none.'}])
        self.assertEqual(self.codes(product='PMS'), [])

    def test_explicit_zero_needs_no_fuel_and_clears_the_line(self):
        moniepoint, zenith = self.line('Moniepoint POS'), self.line('Zenith POS')
        self.record(self.pos(moniepoint), self.pos(zenith, '0'))
        self.assertEqual(self.result()['incomplete'], []); self.assertEqual(self.attention(), [])

    def test_unnamed_amount_is_mentioned_but_does_not_stand_in_for_the_line(self):
        self.line('Zenith POS')
        sent = self.record({'classification': 'pos_sales', 'amount': '40000', 'product_type': 'PMS'})
        row, = self.blanks()
        self.assertEqual(row['fact_ids'], [fact['id'] for fact in sent['financial_facts'] if fact['classification'] == 'pos_sales'])
        self.assertEqual(row['message'], 'Zenith POS (POS sales) was left blank. Enter 0 if there was none. ₦40,000.00 of POS sales was recorded without a line name.')

    def test_credit_and_expense_lines_are_grouped_and_low(self):
        used = self.line('Ade Farms', 'credit_sales')
        for name in ('Bola Transport', 'Chidi Foods'): self.line(name, 'credit_sales')
        for name in ('Diesel for generator', 'Repairs'): self.line(name, 'expense')
        self.record(self.pos(used), {'classification': 'expense', 'amount': '0'}, none=('pos_sales', 'sales_transfer'))
        self.assertEqual(len(self.blanks()), 4)
        self.assertEqual([(item['code'], item['severity'], item['lines']) for item in self.attention() if item['code'] == 'blank_line'], [
            ('blank_line', 'low', ['Bola Transport', 'Chidi Foods']), ('blank_line', 'low', ['Diesel for generator', 'Repairs'])])

    def test_none_answer_covers_every_line_in_the_category(self):
        self.line('GTB transfer', 'sales_transfer'); self.line('Old customer', 'credit_sales')
        used = self.line('Moniepoint POS')
        self.record(self.pos(used))
        self.assertEqual(self.blanks(), [])

    def test_only_lines_in_force_that_day_and_shown_to_the_manager_count(self):
        used = self.line('Moniepoint POS')
        self.line('Not yet', since='2026-02-02'); self.line('Retired', active=False); self.line('Repayments', 'repayment')
        first = self.line('Zenith POS', current=False)
        # Renamed from the next day: this day keeps the earlier name.
        self.line('Zenith POS new', since='2026-02-02', key=first.key, supersedes=first)
        self.record(self.pos(used))
        self.assertEqual([row['field_name'] for row in self.blanks()], ['Zenith POS'])
        # A line backdated after submission was never offered to the manager.
        self.line('Added later')
        FinancialCalculation.objects.all().delete()
        self.api.post(f'/api/trading-days/{DAY}/financial-reconciliation/')
        self.assertEqual([row['field_name'] for row in self.blanks()], ['Zenith POS'])

    def test_fact_on_another_version_of_the_same_line_counts_as_recorded(self):
        first = self.line('Zenith POS')
        self.record(self.pos(first))
        version = self.line('Zenith terminal', key=first.key, supersedes=first, current=False)
        FinancialFieldVersion.objects.filter(pk=version.pk).update(created_at=first.created_at)
        FinancialCalculation.objects.all().delete()
        self.api.post(f'/api/trading-days/{DAY}/financial-reconciliation/')
        self.assertEqual(self.blanks(), [])

    def test_older_record_with_an_unanswered_category_is_not_reported_twice(self):
        self.line('Zenith POS'); self.record({'classification': 'pos_sales', 'amount': '40000', 'product_type': 'PMS'})
        self.official().financial_facts.filter(classification='pos_sales').delete()
        FinancialCalculation.objects.all().delete()
        self.api.post(f'/api/trading-days/{DAY}/financial-reconciliation/')
        self.assertEqual(len(self.blanks()), 1)
        self.assertNotIn('blank_line', self.codes()); self.assertIn('incomplete_answer', self.codes())


class ZeroAmountTests(FigureCase):
    TANK_CAPACITY = '33000'
    def zero_day(self, sale='0', spent='0'):
        # 100 L x 900 = 90,000 cash; the other rows say nothing beyond their amount.
        return self.create(DAY, 'financial'), [
            {'classification': 'gross_cash_sales', 'amount': '90000', 'product_type': 'PMS'},
            {'classification': 'pos_sales', 'amount': sale}, {'classification': 'expense', 'amount': spent},
            {'classification': 'actual_remaining_cash', 'amount': '90000'}]

    def test_zero_rows_need_no_fuel_or_payment_method_and_hide_nothing(self):
        ProductReconciliationSettings.objects.update(calibration_rate=0)  # So 100 L pumped and 100 L gone agree on every measure.
        self.openings(tank='1000', first='0', second='0')
        self.pumps_and_tank(tank='900', first='60', second='40', confirmed_none=['deliveries'])
        rev, facts = self.zero_day()
        self.send(self.patch(rev, financial_facts=facts, confirmed_none=['sales_transfer', 'credit_sales']))
        result = self.result()
        self.assertEqual((result['status'], result['incomplete']), ('available', []))
        self.assertEqual(result['station']['sales_comparison_level'], 'product')
        self.money_is(result['products'][0]['pump_shortage'], '0')
        self.money_is(result['cash']['expected_remaining_cash'], '90000'); self.money_is(result['cash']['cash_discrepancy'], '0')
        self.assertEqual(self.alerts(), {}); self.assertEqual(self.attention(), [])
        self.as_owner()
        metrics = self.api.get('/api/station/reports/periods/', {'start': DAY, 'end': DAY, 'product': 'PMS'}).data['results'][0]['metrics']
        self.money_is(metrics['sales.pos_sales']['total'], '0')

    def test_anything_above_zero_still_needs_both(self):
        rev, facts = self.zero_day('0.01', '0.01')
        rejected = self.send(self.patch(rev, financial_facts=facts, confirmed_none=['sales_transfer', 'credit_sales']), 400)
        self.assertEqual([(row['code'], row['category']) for row in rejected['missing_answers']], [('product', 'pos_sales'), ('payment_method', 'expense'), ('description', 'expense')])
