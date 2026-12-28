"""A figure worded "at least" is never more than the truth, even beside an impossible reading or answer."""
import random
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db import transaction
from daily_ops.models import (EquipmentSnapshot, PhysicalCalculation, ProductPrice, PumpTankMapping, RecalculationObligation, StageDelivery, StageFinancialFact,
                              StageMovement, StageReading, StageRevision, Tank, VerifiedOpening)
from daily_ops.services import financial, physical
from daily_ops.services.processing import process_outstanding
from daily_ops.tests.petrol_station import DAY, NO_SALES
from daily_ops.tests.test_review_findings import NEXT, ReviewCase


class ThirdReviewCase(ReviewCase):
    def capacity(self, value='20000'):
        EquipmentSnapshot.objects.update(tank_capacities={str(pk): value for pk in Tank.objects.values_list('id', flat=True)})

    def add_moves(self, *moves, deliveries=()):
        revision = self.official(stage='operational')
        for tank, kind, quantity, metered in moves:
            StageMovement.objects.create(revision=revision, tank=tank, kind=kind, quantity=quantity, through_nozzle=metered, description='x')
        for tank, day, received in deliveries:
            StageDelivery.objects.create(revision=revision, tank=tank, delivery_date=day, purchased=received, received=received)
        return self.recalculate()

    def spare(self): return Tank.objects.create(station=self.station, label='Spare', product_type='PMS')

    def entry(self, status=200, closing='500', day=DAY, **rows):
        rev = self.patch(self.create(day), **{'confirmed_none': [] if 'deliveries' in rows else ['deliveries'], **rows}, readings=[
            {'tank': pk, 'closing': '500'} for pk in EquipmentSnapshot.objects.latest('id').tank_ids] + [{'nozzle': self.nozzle.id, 'closing': closing}, {'nozzle': self.second.id, 'closing': '0'}])
        for row in rev['readings']: self.upload(rev, row['id'])
        return self.send(rev, status)


class ImpossibleReadingTests(ThirdReviewCase):
    def test_closing_above_capacity_proves_nothing_the_next_day(self):
        # Opening 10,000, 1,000 L sold: the closing 9,000 is typed 90,000. Next day 100 L sold, closing 8,900: nothing is missing.
        self.capacity(); self.openings(tank='10000', first='0', second='0')
        self.pumps_and_tank(tank='90000', first='1000', second='0', confirmed_none=['deliveries'])
        self.pumps_and_tank(NEXT, tank='8900', first='1100', second='0')
        item, = self.found('reading_above_capacity')
        self.assertEqual((item['severity'], item['reading'], item['tank'], item['product']), ('high', 'closing', self.tank.id, 'PMS'))
        self.money_is(item['litres'], '90000'); self.money_is(item['capacity'], '20000')
        for text in (self.tank.label, '90,000 L', '20,000 L'): self.assertIn(text, item['message'])
        self.assertIn(('stock_movement', str(self.tank.id)), self.alerts())
        tank = self.physical(NEXT)['tank_groups'][0]
        self.assertIsNone(tank['raw_shortage_at_least']); self.assertEqual(self.found('fuel_shortage', NEXT), [])
        later, = self.found('reading_above_capacity', NEXT)
        self.assertEqual((later['reading'], later['severity']), ('opening', 'high'))

    def test_delivery_above_capacity_proves_nothing(self):
        self.capacity('2000'); self.small(tank='500', sold='500')
        # 200 L typed 20,000 L beside a delivery dated the day before.
        self.add_moves(deliveries=[(self.tank, DAY, '20000'), (self.tank, '2026-01-31', '1')])
        self.assertIsNone(self.physical()['tank_groups'][0]['raw_shortage_at_least'])
        item, = self.found('reading_above_capacity')
        self.assertEqual((item['reading'], item['severity']), ('delivery', 'high')); self.money_is(item['litres'], '20000')

    def test_meter_above_all_the_fuel_the_tank_held_proves_no_sales(self):
        # 500 L typed 50,000 L; the tank opened with 1,000 L. The other amount makes the exact figure unavailable.
        self.small(tank='500', sold='50000')
        self.cash_only('450000', '450000', extra=[{'classification': 'other', 'amount': '1'}])
        self.assertIsNone(self.result()['products'][0]['pump_shortage_at_least']); self.assertEqual(self.found('sales_shortfall'), [])
        item, = self.found('movement_exceeds_fuel')
        self.assertEqual(item['severity'], 'high'); self.money_is(item['litres'], '50000'); self.money_is(item['moved_litres'], '1000')

    def test_meter_within_the_calibration_allowance_is_not_doubted(self):
        # 1,000 x 1.0425 = 1,042.50.
        self.small(tank='0', sold='1042.50')
        self.assertEqual(self.found('movement_exceeds_fuel'), [])

    def test_use_wrongly_ticked_as_metered(self):
        # 130 L left: 50 sold and 80 to the generator.
        self.small(tank='870', sold='50')
        self.add_moves((self.tank, 'generator', '80', True))
        self.assertIsNone(self.physical()['tank_groups'][0]['raw_shortage_at_least']); self.assertEqual(self.found('fuel_shortage'), [])
        item, = self.found('movement_exceeds_fuel'); self.money_is(item['litres'], '80'); self.money_is(item['moved_litres'], '50')

    def test_ten_litres_beyond_a_wrong_tick_are_still_shown(self):
        # 140 - 50 - 80 = 10.
        self.small(tank='860', sold='50')
        self.add_moves((self.tank, 'generator', '80', True))
        item, = self.found('fuel_shortage'); self.money_is(item['litres'], '10'); self.assertIn('assumed to be right', item['message'])


class WithdrawalTests(ThirdReviewCase):
    def withdraw(self, pk, status=200, **body):
        answer = self.api.post(f'/api/station/openings/{pk}/withdraw/', body, format='json')
        self.assertEqual(answer.status_code, status, answer.data)
        return answer.data

    def replaced(self, reading):
        answer = self.api.post('/api/station/openings/', {'nozzle': self.nozzle.id, 'trading_date': NEXT, 'reading': reading, 'reason': 'New meter', 'meter_replaced': True}, format='json')
        self.assertEqual(answer.status_code, 201, answer.data)
        return answer.data['id']

    def test_withdrawn_replacement_follows_the_previous_closing_and_its_corrections(self):
        self.small(tank='900', sold='100'); self.pumps_and_tank(NEXT, tank='860', first='140', second='0')
        self.as_owner(); first = self.replaced('10'); second = self.replaced('20')
        self.assertEqual(self.withdraw_view(NEXT), ('20.00', second))
        self.as_manager(); self.withdraw(second, 404, reason='Mistake')
        self.as_owner(); self.withdraw(second, 400); self.withdraw(second, 400, reason=' ')
        answer = self.withdraw(second, reason='Recorded on the wrong nozzle')
        self.assertEqual((answer['withdrawn_by'], answer['withdrawal_reason'], answer['meter_replaced']), (self.owner.id, 'Recorded on the wrong nozzle', True))
        self.assertIsNotNone(answer['withdrawn_at']); self.assertEqual([str(day) for day in answer['recalculation']['calculated']], [NEXT])
        # 140 - 100 = 40 L, the same as left the tank.
        self.assertEqual(self.withdraw_view(NEXT), ('100.00', None)); self.money_is(self.physical(NEXT)['tank_groups'][0]['raw_difference'], '0')
        again = self.withdraw(second, reason='Again')
        self.assertEqual((again['withdrawn_at'], again['withdrawal_reason'], again['recalculation']['calculated']), (answer['withdrawn_at'], 'Recorded on the wrong nozzle', []))
        history = {row['id']: row for row in self.api.get('/api/station/openings/', {'nozzle': self.nozzle.id}).data}
        self.assertTrue(history[first]['withdrawn_at'] and history[second]['withdrawn_at'])
        draft = self.patch(self.create(DAY, reason='Misread', expected_official_revision=self.official(stage='operational').id), readings=[
            {'tank': self.tank.id, 'closing': '900'}, {'nozzle': self.nozzle.id, 'closing': '110'}, {'nozzle': self.second.id, 'closing': '0'}])
        for row in draft['readings']: self.upload(draft, row['id'])
        self.send(draft)
        self.assertEqual(self.withdraw_view(NEXT), ('110.00', None))

    def withdraw_view(self, day):
        row = next(row for row in self.physical(day)['nozzles'] if row['nozzle'] == self.nozzle.id)
        return row['opening'], row['verified_opening']

    def test_only_a_replacement_of_the_owners_station_can_be_withdrawn(self):
        self.small(); self.as_owner()
        self.withdraw(VerifiedOpening.objects.filter(nozzle=self.nozzle).get().id, 400, reason='x'); self.withdraw(999999, 404, reason='x')


class TankInUseTests(ThirdReviewCase):
    def setUp(self):
        super().setUp(); self.openings(tank='1000', first='0', second='0')

    def test_refusal_sends_the_manager_to_the_owner(self):
        spare = self.spare()
        for field, row in (('deliveries', {'tank': spare.id, 'delivery_date': DAY, 'purchased': '100', 'received': '100'}),
                           ('movements', {'tank': spare.id, 'kind': 'generator', 'quantity': '5', 'through_nozzle': False})):
            with self.subTest(field), transaction.atomic():
                message = str(self.entry(400, **{field: [row]})[field])
                for text in ('Spare', DAY, 'ask the owner to put it in use', 'Keep the'): self.assertIn(text, message)
                transaction.set_rollback(True)

    def test_proposal_made_before_the_check_is_published_and_shown(self):
        self.entry(); spare = self.spare()
        draft = self.patch(self.create(DAY, reason='Missed', expected_official_revision=self.official(stage='operational').id),
            readings=[{'tank': self.tank.id, 'closing': '500'}, {'nozzle': self.nozzle.id, 'closing': '500'}, {'nozzle': self.second.id, 'closing': '0'}],
            deliveries=[{'tank': spare.id, 'delivery_date': DAY, 'purchased': '100', 'received': '100'}], confirmed_none=[],
            movements=[{'tank': spare.id, 'kind': 'generator', 'quantity': '5', 'through_nozzle': False}])
        for row in draft['readings']: self.upload(draft, row['id'])
        StageRevision.objects.filter(pk=draft['id']).update(status='proposed', submitted_by=self.manager, submitted_at=self.official(stage='operational').submitted_at)
        self.as_owner()
        answer = self.api.post(f'/api/stage-revisions/{draft["id"]}/publish-proposal/', {'expected_version': StageRevision.objects.get(pk=draft['id']).version}, format='json')
        self.assertEqual(answer.status_code, 200, answer.data)
        item, = self.found('delivery_tank_not_in_use'); self.money_is(item['litres'], '100'); self.assertEqual((item['severity'], item['tank']), ('medium', spare.id))
        self.assertEqual(len(self.found('movement_exceeds_fuel')), 1); self.assertEqual(len(self.found('delivery_tank_not_in_use', product='PMS')), 1)

    def test_shortage_names_what_was_booked_on_a_tank_not_in_use(self):
        self.entry(closing='480'); spare = self.spare()
        self.add_moves((spare, 'generator', '20', False))
        # 500 - 480 = 20 L short, and 20 L booked on Spare.
        item, = self.found('fuel_shortage'); self.money_is(item['litres'], '20')
        self.assertIn('20 L was also booked on Spare', item['message']); self.assertEqual(item['booked_elsewhere'], [{'tank': spare.id, 'litres': '20.00', 'kind': 'movement'}])

    def test_return_after_the_pump_moved_names_the_tank_to_use(self):
        other = Tank.objects.create(station=self.station, label='Tank B', product_type='PMS')
        EquipmentSnapshot.objects.update(tank_ids=[self.tank.id, other.id]); VerifiedOpening.objects.create(tank=other, trading_date=DAY, reading='500', verified_by=self.owner)
        PumpTankMapping.objects.create(pump=self.pump, tank=other, effective_from=DAY, recorded_by=self.owner)
        row, = self.entry(400, movements=[{'tank': self.tank.id, 'kind': 'return', 'quantity': '5', 'through_nozzle': True, 'description': 'Test'}])['missing_answers']
        self.assertEqual((row['code'], row['tank']), ('movement_exceeds_meter', self.tank.id)); self.assertIn('now draws from Tank B, record it on that tank', row['message'])

    def test_missing_mapping_is_not_told_as_too_many_litres(self):
        PumpTankMapping.objects.filter(pump=self.pump).delete()
        sent = self.entry(movements=[{'tank': self.tank.id, 'kind': 'return', 'quantity': '5', 'through_nozzle': True, 'description': 'Test'}])
        self.assertIn('mapping', ' '.join(sent['processing']['physical']['reasons']))


class SmallerFindingTests(ThirdReviewCase):
    def test_the_same_cut_saved_again_keeps_its_first_date(self):
        third = '2026-02-03'
        for day in (DAY, NEXT, third): self.cash_only('1', '1', day=day)
        for day in (DAY, NEXT):
            ProductPrice.objects.create(station=self.station, product_type='PMS', kind='selling', amount='880', effective_from=day, created_by=self.manager)
        for day in (NEXT, third):
            item, = self.found('price_set_by_manager', day)
            self.assertEqual((item['since'], item['severity']), (DAY, 'low')); self.money_is(item['old_price'], '900')

    def test_failed_days_take_turns(self):
        days = [date(2026, 2, 1) + timedelta(days=offset) for offset in range(4)]
        with patch('daily_ops.services.financial.calculate', side_effect=RuntimeError('broken')), self.assertLogs('daily_ops.services.processing', 'ERROR'):
            for day in days: self.cash_only('1', '1', day=day.isoformat())
            self.assertEqual(RecalculationObligation.objects.filter(stage='financial', status='failed').count(), 4)
            tried = [[row['trading_date'] for row in process_outstanding(self.station, self.owner, limit=1)[0]] for _ in range(2)]
        # Three tries at a limit of one: the 1st to 3rd, then the 4th, 1st and 2nd.
        self.assertEqual(tried, [days[:3], [days[0], days[1], days[3]]])

    def test_fuel_straight_from_the_tank_shows_its_cost_and_a_missing_reason(self):
        self.small(tank='480', sold='500', movements=[{'tank': self.tank.id, 'kind': 'generator', 'quantity': '20', 'through_nozzle': False}]); self.cash_only('450000', '450000')
        item, = self.found('fuel_movement')
        # 20 x 800 = 16,000.
        self.money_is(item['cost_amount'], '16000'); self.assertNotIn('amount', item); self.assertEqual(item['severity'], 'low')
        self.assertIn('At landing cost it is worth ₦16,000.', item['message']); self.assertIn('No reason was given.', item['message'])


class TruthTests(ThirdReviewCase):
    """Random days whose truth is chosen first, then recorded with mistakes.

    Readings, answers and amounts are only wrong where the record itself shows a contradiction
    or doubt: that is what each least figure is documented to survive.
    """
    PRICES = {'PMS': 900, 'AGO': 1000}

    def setUp(self):
        super().setUp(); self.add_diesel(); self.cash_only('1', '1'); self.unused = {'PMS': self.spare(), 'AGO': Tank.objects.create(station=self.station, label='Spare D', product_type='AGO')}
        self.capacity()
        self.op, self.fin = self.official(stage='operational'), self.official()
        StageRevision.objects.filter(pk=self.fin.pk).update(confirmed_none=NO_SALES); StageRevision.objects.filter(pk=self.op.pk).update(confirmed_none=['deliveries'])
        self.op.refresh_from_db(); self.fin.refresh_from_db(); self.fin.financial_facts.all().delete()

    def fuel(self, rng, tank, nozzle, faults):
        """Record one tank's day; returns the litres truly missing and truly sold."""
        def upto(limit): return rng.choice((0, rng.randint(0, limit)))
        opening, pumped, delivered = rng.randint(2000, 15000), rng.randint(0, 600), upto(4000)
        returned = upto(pumped); metered = upto(pumped - returned); direct, missing = upto(700), upto(300)
        closing = opening + delivered + returned - pumped - direct - missing
        moves = [('return', returned, True), ('generator', metered, True), ('vehicle', direct, False)]
        shown = {'opening': opening, 'closing': closing, 'meter': pumped, 'delivered': delivered}
        product, booked, day = tank.product_type, tank, DAY
        if 'closing' in faults: shown['closing'] = closing * 10 + 20001
        if 'opening' in faults: shown['opening'] = opening * 10 + 20001
        if 'delivery' in faults and delivered: shown['delivered'] = delivered * 10 + 20001
        if 'meter' in faults: shown['meter'] = pumped + 100000
        if 'omitted' in faults: shown['delivered'] = 0
        if 'date' in faults: day = '2026-01-31'
        if 'phantom' in faults: StageDelivery.objects.create(revision=self.op, tank=tank, delivery_date='2026-01-31', purchased=700, received=700)
        # A direct use called metered is only visible when the claims pass the meter.
        if 'tick' in faults and returned + metered + direct > shown['meter']: moves[2] = ('vehicle', direct, True)
        if 'untied' in faults: moves[0] = ('return', returned, False)
        if 'absurd' in faults:
            index = rng.randint(0, 2); kind, quantity, through = moves[index]; moves[index] = (kind, quantity + 1000000, through)
        for index, (kind, quantity, through) in enumerate(moves):
            StageMovement.objects.create(revision=self.op, tank=self.unused[product] if f'stray{index}' in faults else tank, kind=kind, quantity=quantity, through_nozzle=through)
        if shown['delivered']:
            if 'stray3' in faults: booked = self.unused[product]
            StageDelivery.objects.create(revision=self.op, tank=booked, delivery_date=day, purchased=shown['delivered'], received=shown['delivered'])
        StageReading.objects.filter(revision=self.op, tank=tank).update(opening=shown['opening'], closing=shown['closing'])
        StageReading.objects.filter(revision=self.op, nozzle=nozzle).update(opening=0, closing=shown['meter'])
        return missing, pumped - returned - metered

    def fact(self, rng, faults, kind, amount, product='', **extra):
        if amount <= 0: return
        if product and 'fuel unknown' in faults and rng.random() < .5: product, extra = '', {**extra, 'product_unknown': True}
        if 'lineage' in faults and rng.random() < .3: extra['lineage_ambiguous'] = True
        if 'other' in faults and kind != 'actual_remaining_cash' and rng.random() < .3: kind, product, extra = 'other', '', {}
        if kind == 'expense' and 'payment' in faults: extra['payment_method'] = 'unknown'
        StageFinancialFact.objects.create(revision=self.fin, classification=kind, amount=amount, product_type=product, **extra)

    def test_least_figures_never_pass_the_truth(self):
        rng, given = random.Random(20260201), dict.fromkeys(('litres', 'sales', 'station', 'cash'), 0)
        exactly = dict(given)
        fuel_faults = ['closing', 'opening', 'delivery', 'meter', 'omitted', 'date', 'phantom', 'tick', 'untied', 'absurd', 'stray0', 'stray1', 'stray2', 'stray3']
        money_faults = ['fuel unknown', 'lineage', 'other', 'payment']
        def check(name, least, truth, case):
            if least is None: return
            given[name] += 1; exactly[name] += Decimal(least) == truth
            self.assertLessEqual(Decimal(least), truth, (name, case))
        for number in range(300):
            with transaction.atomic():
                missing, short, recorded, cases = {}, {}, 0, []
                money = set(rng.sample(money_faults, rng.randint(0, 2)))
                tanks = {row.tank.product_type: row.tank for row in self.op.readings.filter(tank__isnull=False).select_related('tank')}
                cash = 0
                for product, tank in tanks.items():
                    faults = set(rng.sample(fuel_faults, rng.randint(0, 3))); cases.append((product, sorted(faults)))
                    nozzle = self.op.readings.filter(nozzle__pump__product_type=product).order_by('id').first().nozzle
                    StageReading.objects.filter(revision=self.op, nozzle__pump__product_type=product).update(opening=0, closing=0)
                    missing[tank.id], sold = self.fuel(rng, tank, nozzle, faults)
                    value = sold * self.PRICES[product]
                    short[product] = rng.choice((0, rng.randint(0, value))); paid = value - short[product]
                    by_cash = rng.randint(0, paid); by_pos = rng.randint(0, paid - by_cash); cash += by_cash
                    for kind, amount in (('gross_cash_sales', by_cash), ('pos_sales', by_pos), ('credit_sales', paid - by_cash - by_pos)):
                        self.fact(rng, money, kind, amount, product)
                spent = rng.randint(0, cash); gone = rng.choice((0, rng.randint(0, cash - spent)))
                self.fact(rng, money, 'expense', spent, payment_method='cash')
                # Both answers are always present, so a least figure can be worked out.
                StageFinancialFact.objects.create(revision=self.fin, classification='gross_cash_sales', amount=0, product_type='PMS')
                StageFinancialFact.objects.create(revision=self.fin, classification='actual_remaining_cash', amount=cash - spent - gone)
                case = (number, cases, sorted(money))
                fuel = physical.calculate(self.op)
                result = financial.calculate(self.station, self.op.day.trading_date, self.op, self.fin,
                                             PhysicalCalculation(station=self.station, trading_date=self.op.day.trading_date, revision=self.op, payload=fuel))
                for tank in fuel['tank_groups']: check('litres', tank['raw_shortage_at_least'], missing[tank['tank']], case)
                for row in result['products']: check('sales', row['pump_shortage_at_least'], short[row['product']], case)
                check('station', result['station']['pump_net_shortage_at_least'], sum(short.values()), case)
                check('cash', result['cash']['cash_shortage_at_least'], gone, case)
                transaction.set_rollback(True)
        # The comparison means something only if figures are given, and some are the whole truth.
        for name in given: self.assertGreater(given[name], 20, given); self.assertGreater(exactly[name], 0, exactly)
