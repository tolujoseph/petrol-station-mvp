"""Weaknesses found in independent review, each with the right outcome worked out by hand.

Base day: one tank goes from 1,000 L to 0 and 1,000 L is pumped, at N900 a litre: N900,000.
"""
from datetime import date, timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.core.management import call_command
from django.db import connection
from django.utils import timezone
from daily_ops.models import (DailyEntry, EquipmentSnapshot, FinancialCalculation, Nozzle, PhysicalCalculation, ProductPrice, ProductReconciliationSettings, Pump,
                              PumpTankMapping, StageFinancialFact, StageReading, StageRevision, Tank, TankReading, User, VerifiedOpening)
from daily_ops.tests.petrol_station import DAY, NO_SALES
from daily_ops.tests.test_station_figures import FigureCase

NEXT = '2026-02-02'


class ReviewCase(FigureCase):
    def small(self, tank='0', sold='1000', **extra):
        self.openings(tank='1000', first='0', second='0')
        return self.pumps_and_tank(tank=tank, first=sold, second='0', confirmed_none=['deliveries'], **extra)

    def found(self, code, day=DAY, **params):
        return [item for item in self.attention(day, **params) if item['code'] == code]

    def no_except(self, *kinds): return [name for name in NO_SALES if name not in kinds]

    def recalculate(self, day=DAY):
        for model in (FinancialCalculation, PhysicalCalculation): model.objects.all().delete()
        self.api.post(f'/api/trading-days/{day}/physical/'); self.api.post(f'/api/trading-days/{day}/financial-reconciliation/')
        return self.result(day)

    def add_diesel(self):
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
        # Petrol 100 L x 900 = 90,000. Diesel 100 L x 1,000 = 100,000.
        rev = self.patch(self.create(), confirmed_none=['deliveries'], readings=[
            {'tank': self.tank.id, 'closing': '900'}, {'nozzle': self.nozzle.id, 'closing': '60'}, {'nozzle': self.second.id, 'closing': '40'},
            {'tank': tank.id, 'closing': '400'}, {'nozzle': nozzle.id, 'closing': '100'}])
        for row in rev['readings']: self.upload(rev, row['id'])
        self.send(rev)


class OpeningTests(ReviewCase):
    def test_legacy_reading_never_replaces_a_verified_pilot_opening(self):
        entry = DailyEntry.objects.create(station=self.station, manager=self.manager, entry_date='2026-01-31', status='submitted', submitted_at=timezone.now())
        TankReading.objects.create(daily_entry=entry, tank=self.tank, closing_reading='700')
        self.small(tank='897', sold='100')
        self.money_is(self.physical()['tank_groups'][0]['raw_difference'], '-3')
        self.as_owner()
        saved = self.api.post('/api/station/openings/', {'nozzle': self.nozzle.id, 'trading_date': DAY, 'reading': '1', 'reason': 'Misread'}, format='json')
        self.assertEqual(saved.status_code, 201, saved.data)
        tank = self.physical()['tank_groups'][0]
        # 1,000 - 897 = 103 L out; 100 - 1 = 99 L pumped; 4 L short.
        self.money_is(tank['opening'], '1000'); self.assertIsNone(tank['legacy_tank_reading']); self.assertIsNotNone(tank['verified_opening'])
        self.money_is(tank['raw_difference'], '-4')

    def test_pre_cutover_stage_record_never_supplies_an_opening(self):
        self.small(tank='897', sold='100')
        early = StageRevision.objects.create(day=self.station.trading_days.create(trading_date='2026-01-31'), stage='operational', status='submitted',
                                             created_by=self.manager, submitted_by=self.manager, submitted_at=timezone.now())
        StageReading.objects.create(revision=early, tank=self.tank, closing='700')
        self.as_owner()
        self.api.post('/api/station/openings/', {'nozzle': self.nozzle.id, 'trading_date': DAY, 'reading': '1', 'reason': 'Misread'}, format='json')
        self.money_is(self.physical()['tank_groups'][0]['opening'], '1000')


class MeterTests(ReviewCase):
    def next_day(self, first, status=200, tank='800'):
        rev = self.patch(self.create(NEXT), confirmed_none=['deliveries'], readings=[
            {'tank': self.tank.id, 'closing': tank}, {'nozzle': self.nozzle.id, 'closing': first}, {'nozzle': self.second.id, 'closing': '0'}])
        for row in rev['readings']: self.upload(rev, row['id'])
        return self.send(rev, status)

    def opening(self, status=201, **values):
        response = self.api.post('/api/station/openings/', {'nozzle': self.nozzle.id, 'trading_date': NEXT, 'reading': '0', **values}, format='json')
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def test_closing_below_opening_is_refused_with_both_readings(self):
        self.openings(tank='1000', first='500', second='0')
        rev = self.patch(self.create(), confirmed_none=['deliveries'], readings=[
            {'tank': self.tank.id, 'closing': '0'}, {'nozzle': self.nozzle.id, 'closing': '499'}, {'nozzle': self.second.id, 'closing': '0'}])
        for row in rev['readings']: self.upload(rev, row['id'])
        refused = self.send(rev, 400)
        meter, = refused['meters_below_opening']
        self.assertEqual((meter['nozzle'], meter['pump'], meter['opening'], meter['closing']), (self.nozzle.id, self.pump.id, '500.00', '499.00'))
        for text in (f'Pump {self.pump.label}, nozzle {self.nozzle.label}', '499.00', '500.00', 'Check the reading', 'say that it is right'):
            self.assertIn(text, refused['detail'])
        self.assertEqual(StageRevision.objects.get(pk=rev['id']).status, 'draft')

    def test_a_lower_reading_the_manager_confirms_is_sent_and_told_to_the_owner(self):
        self.small(tank='900', sold='100')
        def reading(**extra): return [{'tank': self.tank.id, 'closing': '860'}, {'nozzle': self.nozzle.id, 'closing': '40', **extra}, {'nozzle': self.second.id, 'closing': '0'}]
        draft = self.patch(self.create(NEXT), confirmed_none=['deliveries'], readings=reading(lower_confirmed=True))
        # Another number is another question.
        draft = self.patch(draft, readings=[{**row, 'closing': '41'} if row.get('nozzle') == self.nozzle.id else row for row in reading()])
        self.assertFalse(any(row['lower_confirmed'] for row in draft['readings']))
        draft = self.patch(draft, readings=reading(lower_confirmed=True))
        for row in draft['readings']: self.upload(draft, row['id'])
        self.send(draft)
        # No litres are made up while it is unsettled, and the owner is told first.
        self.assertIsNone(self.physical(NEXT)['tank_groups'][0]['pump_movement'])
        item, = self.found('meter_lower', NEXT)
        self.assertEqual((item['severity'], item['nozzle']), ('high', self.nozzle.id)); self.assertIn('The manager checked it', item['message'])
        # The owner records the new meter afterwards and the sent day works itself out.
        self.as_owner(); self.opening(meter_replaced=True, reason='Meter head replaced')
        self.assertEqual(self.found('meter_lower', NEXT), [])
        self.money_is(self.physical(NEXT)['tank_groups'][0]['raw_difference'], '0')

    def test_unchanged_meter_is_accepted(self):
        self.small(tank='1000', sold='0')
        self.money_is(self.physical()['tank_groups'][0]['pump_movement'], '0')

    def test_corrections_and_publication_are_refused_too(self):
        self.small(tank='900', sold='100')
        VerifiedOpening.objects.filter(nozzle=self.nozzle).update(reading='50')
        for user in (self.as_owner, self.as_manager):
            user()
            draft = self.create(DAY, reason='Misread', expected_official_revision=self.official(stage='operational').id)
            draft = self.patch(draft, readings=[{'tank': self.tank.id, 'closing': '900'}, {'nozzle': self.nozzle.id, 'closing': '49'}, {'nozzle': self.second.id, 'closing': '0'}])
            for row in draft['readings']: self.upload(draft, row['id'])
            self.assertIn('meters_below_opening', self.send(draft, 400))
            StageRevision.objects.filter(pk=draft['id']).update(status='proposed', submitted_by=self.manager, submitted_at=timezone.now())
            self.as_owner()
            published = self.api.post(f'/api/stage-revisions/{draft["id"]}/publish-proposal/', {'expected_version': draft['version']}, format='json')
            self.assertEqual(published.status_code, 400); self.assertIn('meters_below_opening', published.data)

    def test_replaced_meter_starts_from_the_owners_reading_and_later_days_follow_it(self):
        self.small(tank='900', sold='100')
        self.next_day('40', 400)
        self.as_owner()
        # An ordinary opening does not outrank the previous closing, so it is refused, not ignored.
        self.opening(400, reason='New meter')
        self.as_manager(); draft = self.create(NEXT)
        self.assertEqual(self.api.post(f'/api/stage-revisions/{draft["id"]}/submit/', {'expected_version': draft['version']}, format='json').status_code, 400)
        self.opening(404, reason='New meter', meter_replaced=True)
        self.as_owner()
        self.opening(400, meter_replaced=True)
        self.opening(400, meter_replaced=True, reason='New', nozzle=None, tank=self.tank.id)
        saved = self.opening(meter_replaced=True, reason='Meter head replaced')
        self.assertEqual((saved['meter_replaced'], saved['reason'], saved['verified_by']), (True, 'Meter head replaced', self.owner.id))
        self.as_manager()
        sent = self.send(draft)
        row, = [row for row in sent['readings'] if row['nozzle'] == self.nozzle.id]
        self.assertEqual((row['opening'], row['verified_opening'], row['opening_source']), ('0.00', saved['id'], None))
        # 900 - 800 = 100 L out of the tank, 40 L on the new meter: 60 L short, not hidden.
        self.money_is(self.physical(NEXT)['tank_groups'][0]['raw_difference'], '-60')
        self.pumps_and_tank('2026-02-03', tank='790', first='50', second='0')
        self.money_is(self.physical('2026-02-03')['tank_groups'][0]['raw_difference'], '0')

    def test_old_record_with_a_backwards_meter_names_the_nozzle(self):
        self.small(tank='900', sold='100')
        StageReading.objects.filter(nozzle=self.nozzle).update(opening='500', closing='499')
        self.recalculate()
        item, = self.found('calculation_partial')
        self.assertIn(f'Pump {self.pump.label}, nozzle {self.nozzle.label}: Negative cumulative meter movement', item['message'])

    def test_tank_that_rises_without_a_delivery_is_told_to_the_owner(self):
        self.small(tank='1050', sold='100')
        item, = self.found('tank_rise')
        self.money_is(item['litres'], '50'); self.assertEqual((item['severity'], item['tank']), ('high', self.tank.id))


class ManagerChoiceTests(ReviewCase):
    def test_price_lowered_before_the_money_record_shows_what_it_is_worth(self):
        today = timezone.localdate(timezone=ZoneInfo('Africa/Lagos')).isoformat()
        self.station.operational_cutover = today; self.station.save(update_fields=['operational_cutover']); self.station.refresh_from_db()
        EquipmentSnapshot.objects.update(effective_from=today)
        for equipment, value in (({'tank': self.tank}, 1000), ({'nozzle': self.nozzle}, 0), ({'nozzle': self.second}, 0)):
            VerifiedOpening.objects.create(trading_date=today, reading=value, verified_by=self.owner, **equipment)
        self.pumps_and_tank(today, tank='0', first='1000', second='0', confirmed_none=['deliveries'])
        changed = self.api.post('/api/station/prices/', {'product_type': 'PMS', 'kind': 'selling', 'amount': '850', 'effective_from': today}, format='json')
        self.assertEqual(changed.status_code, 201, changed.data)
        self.cash_only('850000', '850000', day=today)
        item, = self.found('price_set_by_manager', today)
        self.assertEqual(item['severity'], 'medium')
        self.money_is(item['litres'], '1000')
        self.money_is(item['pump_revenue_at_old_price'], '900000'); self.money_is(item['pump_revenue_at_new_price'], '850000')
        self.assertIn('₦50,000 less', item['message'])

    def test_return_needs_a_reason_and_is_listed_with_its_value(self):
        move = {'tank': self.tank.id, 'kind': 'return', 'quantity': '500', 'through_nozzle': True}
        self.openings(tank='1000', first='0', second='0')
        rev = self.patch(self.create(), confirmed_none=['deliveries'], movements=[{**move, 'quantity': '300'}, {**move, 'kind': 'other', 'quantity': '300', 'description': ' '}, {**move, 'kind': 'generator', 'quantity': '300'}, {**move, 'quantity': '0'}],
                         readings=[{'tank': self.tank.id, 'closing': '0'}, {'nozzle': self.nozzle.id, 'closing': '1000'}, {'nozzle': self.second.id, 'closing': '0'}])
        for row in rev['readings']: self.upload(rev, row['id'])
        self.assertEqual([{key: row[key] for key in ('code', 'category', 'fact', 'movement')} for row in self.send(rev, 400)['missing_answers']],
                         [{'code': 'movement_reason', 'category': 'movements', 'fact': None, 'movement': row['id']} for row in rev['movements'][:2]])
        # Own use straight from the tank is unmetered, so it has no sales value.
        rev = self.patch(rev, movements=[{**move, 'description': 'Hose test'}, {**move, 'kind': 'generator', 'quantity': '20', 'through_nozzle': False}])
        self.send(rev); self.cash_only('450000', '450000')
        returned, own = self.found('fuel_movement')
        self.assertEqual((returned['severity'], returned['kind'], returned['through_nozzle'], returned['description'], returned['tank']), ('medium', 'return', True, 'Hose test', self.tank.id))
        self.money_is(returned['litres'], '500'); self.money_is(returned['amount'], '450000')
        self.assertIn('was recorded by the manager', returned['message']); self.assertIn('Please check', returned['message'])
        self.assertEqual((own['severity'], own['kind'], 'amount' in own), ('low', 'generator', False))
        self.assertEqual(self.found('fuel_movement', product='AGO'), [])

    def test_credit_needs_a_customer_and_expense_a_description(self):
        self.small()
        facts = [{'classification': 'gross_cash_sales', 'amount': '500000', 'product_type': 'PMS'}, {'classification': 'actual_remaining_cash', 'amount': '500000'},
                 {'classification': 'credit_sales', 'amount': '300000', 'product_type': 'PMS'}, {'classification': 'credit_sales', 'amount': '100000', 'product_type': 'PMS', 'recipient': 'ade  farms'},
                 {'classification': 'expense', 'amount': '1', 'payment_method': 'pos'}, {'classification': 'expense', 'amount': '2', 'payment_method': 'pos', 'recipient': 'Mechanic'}]
        rev = self.patch(self.create(DAY, 'financial'), financial_facts=facts, confirmed_none=['pos_sales', 'sales_transfer'])
        rows = rev['financial_facts']
        self.assertEqual([(row['code'], row['category'], row['fact']) for row in self.send(rev, 400)['missing_answers']],
                         [('customer', 'credit_sales', rows[2]['id']), ('description', 'expense', rows[4]['id'])])
        self.send(self.patch(rev, financial_facts=[{'id': row['id'], 'amount': row['amount'], **({'recipient': 'Ade Farms'} if row['id'] == rows[2]['id'] else {}),
                                                    **({'description': 'Fuse'} if row['id'] == rows[4]['id'] else {})} for row in rows]))
        item, = self.found('new_credit')
        self.money_is(item['amount'], '400000'); self.assertEqual(item['severity'], 'low')
        self.assertEqual(item['customers'], [{'name': 'Ade Farms', 'amount': '400000.00'}])


class ProvableShortageTests(ReviewCase):
    def test_zero_other_row_changes_nothing(self):
        self.small()
        self.cash_only('500000', '300000', extra=[{'classification': 'other', 'amount': '0'}])
        result = self.result()
        self.assertEqual((result['status'], result['incomplete'], result['unresolved_fact_ids']), ('available', [], []))
        self.money_is(result['products'][0]['pump_shortage'], '400000'); self.money_is(result['cash']['cash_discrepancy'], '200000')
        self.assertIsNone(result['products'][0]['pump_shortage_at_least']); self.assertIsNone(result['cash']['cash_shortage_at_least'])
        self.as_owner()
        report = self.api.get('/api/station/reports/periods/', {'start': DAY, 'end': DAY}).data['results'][0]['metrics']
        self.money_is(report['sales.gross_cash_sales']['total'], '500000')

    def test_other_amount_lowers_the_provable_shortage_but_does_not_remove_it(self):
        self.small()
        # 900,000 - 500,000 - 10 = 399,990 of sales; 500,000 - 300,000 - 10 = 199,990 of cash.
        self.cash_only('500000', '300000', extra=[{'classification': 'other', 'amount': '10'}])
        result = self.result(); row = result['products'][0]
        self.assertIsNone(row['pump_shortage']); self.assertIsNone(result['cash']['cash_discrepancy'])
        self.money_is(row['pump_shortage_at_least'], '399990'); self.assertTrue(row['pump_shortage_at_least_exceeds_tolerance'])
        self.money_is(result['cash']['cash_shortage_at_least'], '199990')
        gap, = result['incomplete']
        self.assertEqual((gap['code'], gap['category']), ('unresolved', 'other')); self.money_is(gap['amount'], '10')
        alerts = self.alerts()
        self.assertTrue(alerts[('pump_financial', 'PMS')].details['at_least']); self.assertTrue(alerts[('cash', '')].details['at_least'])
        self.assertIn(('incomplete', 'unresolved'), alerts); self.assertNotIn(('pump_financial', 'station'), alerts)
        sales, = self.found('sales_shortfall'); cash, = self.found('cash_shortfall')
        self.assertEqual((sales['severity'], sales['at_least'], cash['severity'], cash['at_least']), ('high', True, 'high', True))
        self.assertIn('at least ₦399,990', sales['message']); self.assertIn('at least ₦199,990', cash['message'])
        self.assertEqual(sales['alert_id'], alerts[('pump_financial', 'PMS')].id); self.assertEqual(cash['alert_id'], alerts[('cash', '')].id)

    def test_one_naira_paid_an_unknown_way_does_not_hide_missing_cash(self):
        self.small()
        self.cash_only('900000', '700000', none=self.no_except('expense'), extra=[{'classification': 'expense', 'amount': '1', 'payment_method': 'unknown', 'description': 'Water'}])
        self.assertIsNone(self.result()['cash']['cash_discrepancy'])
        item, = self.found('cash_shortfall')
        self.money_is(item['amount'], '199999'); self.assertIn('at least ₦199,999', item['message'])

    def test_one_naira_of_unknown_fuel_does_not_hide_a_petrol_shortage_or_net_it_with_diesel(self):
        self.add_diesel()
        # Petrol 90,000 - 70,000 = 20,000 short, less the N1; diesel 119,999 is 19,999 over.
        self.money(facts=[{'classification': 'gross_cash_sales', 'amount': '70000', 'product_type': 'PMS'}, {'classification': 'gross_cash_sales', 'amount': '119999', 'product_type': 'AGO'},
                          {'classification': 'pos_sales', 'amount': '1', 'product_unknown': True}, {'classification': 'actual_remaining_cash', 'amount': '189999'}],
                   none=['sales_transfer', 'credit_sales', 'expense'])
        rows = {row['product']: row for row in self.result()['products']}
        self.money_is(rows['PMS']['pump_shortage_at_least'], '19999'); self.assertIsNone(rows['AGO']['pump_shortage_at_least'])
        self.assertIsNone(rows['PMS']['pump_shortage'])
        item, = self.found('sales_shortfall')
        self.money_is(item['amount'], '19999'); self.assertEqual((item['product'], item['at_least'], 'level' in item), ('PMS', True, False))
        self.assertEqual({key for key in self.alerts() if key[0] == 'pump_financial'}, {('pump_financial', 'PMS')})
        self.assertEqual(self.found('sales_shortfall', product='AGO'), [])

    def test_station_shortage_beyond_one_fuel_is_told_once(self):
        self.add_diesel()
        # Petrol 90,000 - 50,000 - 10,000 = 30,000 at least. Station 190,000 - 150,000 = 40,000 net.
        self.money(facts=[{'classification': 'gross_cash_sales', 'amount': '50000', 'product_type': 'PMS'}, {'classification': 'gross_cash_sales', 'amount': '90000', 'product_type': 'AGO'},
                          {'classification': 'pos_sales', 'amount': '10000', 'product_unknown': True}, {'classification': 'actual_remaining_cash', 'amount': '140000'}],
                   none=['sales_transfer', 'credit_sales', 'expense'])
        item, = self.found('sales_shortfall')
        self.money_is(item['amount'], '30000'); self.assertIn('Whole station, net of all fuels: ₦40,000 less', item['message'])

    def test_no_fuel_known_and_an_other_amount_still_prove_a_station_shortage(self):
        self.add_diesel()
        # 190,000 - 120,000 - 5 = 69,995, though either fuel alone could be covered.
        self.money(facts=[{'classification': 'gross_cash_sales', 'amount': '120000', 'product_unknown': True}, {'classification': 'other', 'amount': '5'},
                          {'classification': 'actual_remaining_cash', 'amount': '120000'}], none=NO_SALES)
        result = self.result()
        self.assertIsNone(result['station']['pump_net_discrepancy']); self.money_is(result['station']['pump_net_shortage_at_least'], '69995')
        item, = self.found('sales_shortfall')
        self.assertEqual((item['level'], item['net'], item['at_least']), ('station', True, True)); self.assertIn(('pump_financial', 'station'), self.alerts())

    def test_the_agreed_tolerance_applies_to_a_provable_shortage(self):
        self.small()
        for sold, exceeds in (('898999', False), ('898998.99', True)):
            with self.subTest(sold=sold):
                if self.official_exists():
                    self.as_owner()
                    draft = self.create(DAY, 'financial', reason='Count again', expected_official_revision=self.official().id)
                    self.send(self.patch(draft, financial_facts=[{'id': row['id'], 'amount': '1' if row['classification'] == 'other' else sold} for row in draft['financial_facts']]))
                    self.as_manager()
                else:
                    self.cash_only(sold, sold, extra=[{'classification': 'other', 'amount': '1'}])
                self.assertIs(self.result()['products'][0]['pump_shortage_at_least_exceeds_tolerance'], exceeds)
                self.assertEqual(bool(self.found('sales_shortfall')), exceeds); self.assertEqual(('pump_financial', 'PMS') in self.alerts(), exceeds)

    def official_exists(self): return StageRevision.objects.filter(stage='financial', status='submitted').exists()

    def test_nothing_is_claimed_when_a_needed_answer_is_missing(self):
        self.small()
        self.cash_only('500000', '300000', extra=[{'classification': 'other', 'amount': '10'}])
        StageRevision.objects.filter(stage='financial').update(confirmed_none=[])
        result = self.recalculate()
        self.assertIsNone(result['products'][0]['pump_shortage_at_least']); self.assertIsNone(result['cash']['cash_shortage_at_least'])

    def test_unverified_facts_count_against_the_claim_and_repayment_is_unknown_not_zero(self):
        self.small()
        self.cash_only('500000', '300000', none=self.no_except('pos_sales'), extra=[
            {'classification': 'pos_sales', 'amount': '50000', 'product_type': 'PMS'}, {'classification': 'repayment', 'amount': '5000'}])
        StageFinancialFact.objects.filter(classification__in=('pos_sales', 'repayment')).update(lineage_ambiguous=True)
        result = self.recalculate()
        # 900,000 - 500,000 - 50,000 that may be a duplicate = 350,000.
        self.money_is(result['products'][0]['pump_shortage_at_least'], '350000')
        self.assertIn('repayment', result['cash']['other_cash_movements']); self.assertIsNone(result['cash']['other_cash_movements']['repayment'])


class ProcessingReviewTests(ReviewCase):
    def days(self, count=3):
        self.openings(tank='20000', first='0', second='0')
        for index in range(count):
            day = (date(2026, 2, 1) + timedelta(days=index)).isoformat()
            self.pumps_and_tank(day, tank=str(20000 - 100 * (index + 1)), first=str(100 * (index + 1)), second='0', confirmed_none=['deliveries'])
            self.cash_only('90000', '90000', day=day)

    def current_days(self): return [str(row.trading_date) for row in FinancialCalculation.objects.filter(current=True).order_by('trading_date')]

    def test_resolving_ambiguity_recalculates_later_days_and_a_repeat_continues(self):
        self.days()
        fact = self.official().financial_facts.first()
        StageFinancialFact.objects.filter(pk=fact.pk).update(lineage_ambiguous=True)
        self.as_owner()
        body = {'expected_revision': fact.revision_id, 'idempotency_key': str(uuid4()), 'reason': 'x', 'decisions': [{'fact_id': fact.id, 'decision': 'independent', 'reason': 'y'}]}
        url = f'/api/trading-days/{DAY}/financial-ambiguity-resolutions/'
        with patch('daily_ops.services.processing.MAX_FOLLOWING_DAYS', 1):
            first = self.api.post(url, body, format='json')
            self.assertEqual(first.status_code, 201, first.data)
            self.assertEqual([[str(day) for day in first.data['following'][key]] for key in ('calculated', 'pending')], [['2026-02-02'], ['2026-02-03']])
            again = self.api.post(url, body, format='json')
        self.assertEqual((again.status_code, again.data['following']['pending']), (200, []))
        self.assertEqual(self.current_days(), [DAY, NEXT, '2026-02-03'])

    def test_repeating_a_submission_continues_days_left_pending(self):
        self.days(); self.as_owner()
        with patch('daily_ops.services.processing.MAX_FOLLOWING_DAYS', 1):
            draft = self.create(DAY, 'financial', reason='Notes', expected_official_revision=self.official().id)
            self.assertEqual([str(day) for day in self.send(draft)['processing']['following']['pending']], ['2026-02-03'])
            self.assertEqual(self.send(draft)['processing']['following']['pending'], [])
        self.assertEqual(self.current_days(), [DAY, NEXT, '2026-02-03'])

    def test_low_stock_limit_changes_the_warning_and_no_result(self):
        self.days(2); self.as_owner()
        before = list(PhysicalCalculation.objects.values_list('id', 'current', 'payload')) + list(FinancialCalculation.objects.values_list('id', 'current', 'payload'))
        with self.captureOnCommitCallbacks(execute=True):
            saved = self.api.post(f'/api/station/equipment/tanks/{self.tank.id}/threshold-attestations/', {'trading_date': DAY, 'threshold': '19900', 'reason': 'x'}, format='json')
        self.assertEqual(saved.status_code, 201, saved.data)
        self.assertEqual(before, list(PhysicalCalculation.objects.values_list('id', 'current', 'payload')) + list(FinancialCalculation.objects.values_list('id', 'current', 'payload')))
        self.assertTrue(self.physical()['tank_groups'][0]['low_stock']); self.assertIn(('low_inventory', str(self.tank.id)), self.alerts())

    def test_admin_with_a_supervisor_role_can_publish_and_nothing_more(self):
        self.small(); self.cash_only('900000', '800000')
        admin = User.objects.create_user(username='adm', station=self.station, role='supervisor', is_staff=True, is_superuser=True)
        plain = User.objects.create_user(username='sup', station=self.station, role='supervisor')
        draft = self.create(DAY, 'financial', reason='Recount', expected_official_revision=self.official().id)
        proposed = self.send(self.patch(draft, financial_facts=[{'id': row['id'], 'amount': '900000'} for row in draft['financial_facts']]))
        url = f'/api/stage-revisions/{draft["id"]}/publish-proposal/'
        self.api.force_authenticate(plain)
        self.assertEqual(self.api.post(url, {'expected_version': proposed['version']}, format='json').status_code, 404)
        self.api.force_authenticate(admin)
        published = self.api.post(url, {'expected_version': proposed['version']}, format='json')
        self.assertEqual(published.status_code, 200, published.data)
        self.assertEqual(published.data['processing']['financial']['status'], 'available')
        self.assertEqual(FinancialCalculation.objects.get(current=True).calculated_by, admin)
        for path, body in ((f'/api/trading-days/{DAY}/financial-reconciliation/', {}), (f'/api/trading-days/{DAY}/physical/', {}),
                           ('/api/station/recalculate/', {'start': DAY, 'end': DAY}), (f'/api/trading-days/{DAY}/financial/draft/', {}),
                           ('/api/station/openings/', {'nozzle': self.nozzle.id, 'trading_date': DAY, 'reading': '1', 'reason': 'x'})):
            with self.subTest(path=path): self.assertEqual(self.api.post(path, body, format='json').status_code, 404)
        self.as_manager(); self.money_is(self.result()['cash']['cash_discrepancy'], '0')

    def test_results_saved_before_the_current_checks_are_outdated_until_replaced(self):
        self.small()
        self.money(facts=[{'classification': 'gross_cash_sales', 'amount': '500000', 'product_unknown': True}, {'classification': 'actual_remaining_cash', 'amount': '500000'}], none=NO_SALES)
        self.cash_only('90000', '90000', day=NEXT)  # A money record alone is covered too.
        for model in (PhysicalCalculation, FinancialCalculation):
            for row in model.objects.all():
                del row.payload['payload_version']
                row.payload.pop('incomplete')
                model.objects.filter(pk=row.pk).update(payload=row.payload)
        for day in (DAY, NEXT): self.assertEqual(self.found('incomplete_answer', day), [])
        for day in (DAY, NEXT): self.assertEqual(len(self.found('calculation_outdated', day)), 1)
        def run(*flags):
            out = StringIO(); call_command('retry_calculations', '--outdated', *flags, station=self.station.id, owner=self.owner.id, stdout=out); return out.getvalue()
        ids, earlier = list(FinancialCalculation.objects.values_list('id', 'current')), FinancialCalculation.objects.filter(current=False).count()
        self.assertIn('Would replace 2 day(s)', run()); self.assertEqual(list(FinancialCalculation.objects.values_list('id', 'current')), ids)
        self.assertIn('Replaced 2 day(s)', run('--apply')); self.assertIn('Replaced 0 day(s)', run('--apply'))
        self.assertEqual(self.found('calculation_outdated'), []); self.assertEqual(self.found('calculation_outdated', NEXT), [])
        self.assertEqual(len(self.found('incomplete_answer')), 1); self.assertEqual(FinancialCalculation.objects.filter(current=False).count(), earlier + 2)

    def test_previous_application_version_can_still_insert_rows(self):
        self.small(); self.cash_only('900000', '900000')
        rows = {}
        with connection.cursor() as cursor:
            for model, added in ((StageRevision, 'confirmed_none'), (StageFinancialFact, 'product_unknown'), (VerifiedOpening, 'meter_replaced'), (VerifiedOpening, 'withdrawal_reason')):
                table = connection.ops.quote_name(model._meta.db_table)
                columns = ', '.join(connection.ops.quote_name(field.column) for field in model._meta.concrete_fields if field.name not in ('id', added))
                cursor.execute(f'INSERT INTO {table} ({columns}) SELECT {columns} FROM {table} ORDER BY id DESC LIMIT 1')
                rows[added] = getattr(model.objects.latest('id'), added)
        self.assertEqual(rows, {'confirmed_none': [], 'product_unknown': False, 'meter_replaced': False, 'withdrawal_reason': ''})
