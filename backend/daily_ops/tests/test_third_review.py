"""A figure worded "at least" is never more than the truth, even beside an impossible reading or answer."""
import random
import re
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4
from xml.etree import ElementTree
from zipfile import ZipFile

from django.db import transaction
from daily_ops.models import (EquipmentSnapshot, FinancialAmbiguityResolution, FinancialCalculation, Nozzle, PhysicalCalculation, ProductPrice, Pump, PumpTankMapping, RecalculationObligation, StageDelivery, StageFinancialFact,
                              StageMovement, StageReading, StageRevision, Tank, VerifiedOpening)
from daily_ops.services import attention, financial, physical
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

    def test_fuel_on_an_unlisted_tank_is_accepted_and_told_to_the_owner(self):
        spare = self.spare()
        for field, row in (('deliveries', {'tank': spare.id, 'delivery_date': DAY, 'purchased': '100', 'received': '100'}),
                           ('movements', {'tank': spare.id, 'kind': 'generator', 'quantity': '5', 'through_nozzle': False})):
            with self.subTest(field), transaction.atomic():
                self.entry(200, **{field: [row]})
                code = 'delivery_tank_not_in_use' if field == 'deliveries' else 'movement_exceeds_fuel'
                self.assertIn('not', self.found(code)[0]['message'])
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

    The station has two petrol tanks, each with its own pump, and a diesel tank. A claimed
    shortage may pass the truth only if it is marked as resting on an impossible reading,
    and every impossible reading must be named by a high entry. A tank of unknown capacity
    is excused, because there an impossible reading cannot be told from a possible one.
    """
    PRICES = {'PMS': 900, 'AGO': 1000}
    IMPOSSIBLE = ('opening', 'closing', 'delivery', 'purchase', 'meter')

    def setUp(self):
        super().setUp(); self.add_diesel(); self.cash_only('1', '1')
        self.op, self.fin = self.official(stage='operational'), self.official()
        other = Tank.objects.create(station=self.station, label='Petrol 2', product_type='PMS')
        pump = Pump.objects.create(station=self.station, label='P2', product_type='PMS'); nozzle = Nozzle.objects.create(pump=pump, label='P2N1')
        mapping = PumpTankMapping.objects.create(pump=pump, tank=other, effective_from='2026-01-01', recorded_by=self.owner)
        StageReading.objects.create(revision=self.op, tank=other, opening=0, closing=0); StageReading.objects.create(revision=self.op, nozzle=nozzle, mapping=mapping, opening=0, closing=0)
        snapshot = EquipmentSnapshot.objects.latest('id')
        EquipmentSnapshot.objects.update(nozzle_ids=[*snapshot.nozzle_ids, nozzle.id], tank_ids=[*snapshot.tank_ids, other.id])
        self.unused = {'PMS': self.spare(), 'AGO': Tank.objects.create(station=self.station, label='Spare D', product_type='AGO')}
        StageRevision.objects.filter(pk=self.fin.pk).update(confirmed_none=NO_SALES); StageRevision.objects.filter(pk=self.op.pk).update(confirmed_none=['deliveries'])
        self.fin.refresh_from_db(); self.fin.financial_facts.all().delete()
        # One nozzle per tank: the second petrol nozzle of the first pump stays still.
        self.tanks = [(self.tank, self.nozzle), (other, nozzle)]
        diesel = self.op.readings.get(nozzle__pump__product_type='AGO').nozzle
        self.tanks.append((self.op.readings.get(tank__product_type='AGO').tank, diesel))
        StageReading.objects.filter(revision=self.op).update(opening=0, closing=0)

    def fuel(self, rng, tank, nozzle, faults, strays):
        """Record one tank's day; returns the litres truly missing, truly sold, booked elsewhere, and the readings no tank could give."""
        def upto(limit): return rng.choice((0, rng.randint(0, limit)))
        opening, pumped, delivered = rng.randint(2000, 15000), rng.randint(0, 600), upto(4000)
        returned = upto(pumped); metered = upto(pumped - returned); direct, missing = upto(700), upto(300)
        closing = opening + delivered + returned - pumped - direct - missing
        moves = [('return', returned, True), ('generator', metered, True), ('vehicle', direct, False)]
        shown = {'opening': opening, 'closing': closing, 'meter': pumped, 'delivery': delivered}
        product, booked, day, impossible = tank.product_type, tank, DAY, {}
        for name in ('opening', 'closing', 'delivery'):
            if name in faults and (delivered or name != 'delivery'): shown[name] = impossible[name] = shown[name] * 10 + 20001
        bought = shown['delivery']
        if 'purchase' in faults and delivered: bought = impossible['purchase'] = delivered * 100 + 200001
        if 'omitted' in faults: shown['delivery'] = 0
        if 'date' in faults: day = '2026-01-31'
        if 'phantom' in faults: StageDelivery.objects.create(revision=self.op, tank=tank, delivery_date='2026-01-31', purchased=700, received=700)
        if 'meter' in faults:
            # More than this tank can have held, but often less than the other petrol tank holds.
            most = 100000 if impossible or strays else opening + delivered + returned + 700
            shown['meter'] = impossible['meter'] = most * 105 // 100 + 1
        # A direct use called metered is only visible when the claims on this tank pass its meter.
        if 'tick' in faults and not faults & {'stray0', 'stray1', 'stray2'} and returned + metered + direct > shown['meter']: moves[2] = ('vehicle', direct, True)
        if 'untied' in faults: moves[0] = ('return', returned, False)
        if 'absurd' in faults:
            index = rng.randint(0, 2); kind, quantity, through = moves[index]; moves[index] = (kind, quantity + 1000000, through)
        for index, (kind, quantity, through) in enumerate(moves):
            StageMovement.objects.create(revision=self.op, tank=self.unused[product] if f'stray{index}' in faults else tank, kind=kind, quantity=quantity, through_nozzle=through)
        if shown['delivery']:
            if 'stray3' in faults: booked = self.unused[product]; impossible.pop('delivery', None); impossible.pop('purchase', None)
            StageDelivery.objects.create(revision=self.op, tank=booked, delivery_date=day, purchased=bought, received=shown['delivery'])
        else:
            impossible.pop('delivery', None); impossible.pop('purchase', None)
        StageReading.objects.filter(revision=self.op, tank=tank).update(opening=shown['opening'], closing=shown['closing'])
        StageReading.objects.filter(revision=self.op, nozzle=nozzle).update(opening=0, closing=shown['meter'])
        return {'missing': missing, 'sold': pumped - returned - metered, 'elsewhere': direct if 'stray2' in faults else 0, 'impossible': impossible}

    def fact(self, rng, faults, kind, amount, product='', **extra):
        if amount <= 0: return
        if product and 'fuel unknown' in faults and rng.random() < .5: product, extra = '', {**extra, 'product_unknown': True}
        if 'lineage' in faults and rng.random() < .3: extra['lineage_ambiguous'] = True
        if 'other' in faults and kind != 'actual_remaining_cash' and rng.random() < .3: kind, product, extra = 'other', '', {}
        if kind == 'expense' and 'payment' in faults: extra['payment_method'] = 'unknown'
        StageFinancialFact.objects.create(revision=self.fin, classification=kind, amount=amount, product_type=product, **extra)

    def one_day(self, rng, seen):
        fuel_faults = [*self.IMPOSSIBLE, 'omitted', 'date', 'phantom', 'tick', 'untied', 'absurd', 'stray0', 'stray1', 'stray2', 'stray3']
        money = set(rng.sample(['fuel unknown', 'lineage', 'other', 'payment'], rng.choice((0, 0, 1, 2))))
        # Often one impossible reading on an otherwise plain day, as a manager would mistype it.
        plain = rng.random() < .4
        chosen = [set() for _ in self.tanks] if plain else [set(rng.sample(fuel_faults, rng.randint(0, 3))) for _ in self.tanks]
        if plain: rng.choice(chosen).add(rng.choice(self.IMPOSSIBLE))
        unknown = {tank.id for tank, _ in self.tanks if rng.random() < .15}
        EquipmentSnapshot.objects.update(tank_capacities={str(tank.id): None if tank.id in unknown else '20000' for tank, _ in self.tanks})
        op = StageRevision.objects.get(pk=self.op.pk)
        truth = {tank.id: self.fuel(rng, tank, nozzle, faults, any('stray3' in item for item in chosen)) for (tank, nozzle), faults in zip(self.tanks, chosen)}
        blind = {pk for pk in unknown if truth[pk]['impossible']}
        product_of = {tank.id: tank.product_type for tank, _ in self.tanks}
        short, cash = {}, 0
        for product, unit in self.PRICES.items():
            value = sum(row['sold'] for pk, row in truth.items() if product_of[pk] == product) * unit
            short[product] = rng.choice((0, rng.randint(0, value))); paid = value - short[product]
            by_cash = rng.randint(0, paid); by_pos = rng.randint(0, paid - by_cash); cash += by_cash
            for kind, amount in (('gross_cash_sales', by_cash), ('pos_sales', by_pos), ('credit_sales', paid - by_cash - by_pos)):
                self.fact(rng, money, kind, amount, product)
        spent = rng.randint(0, cash); gone = rng.choice((0, rng.randint(0, cash - spent)))
        self.fact(rng, money, 'expense', spent, payment_method='cash')
        # Both answers are always present, so a figure can be worked out.
        StageFinancialFact.objects.create(revision=self.fin, classification='gross_cash_sales', amount=0, product_type='PMS')
        StageFinancialFact.objects.create(revision=self.fin, classification='actual_remaining_cash', amount=cash - spent - gone)
        day = op.day.trading_date
        fuel = physical.calculate(op)
        result = financial.calculate(self.station, day, op, self.fin, PhysicalCalculation(station=self.station, trading_date=day, revision=op, payload=fuel))
        entries, names = [], {tank.id: tank.label for tank, _ in self.tanks}
        def add(code, severity, message, alert=None, **values): entries.append({'code': code, 'severity': severity, 'message': message, **values})
        attention.fuel_findings(add, fuel, names, None); attention.capacity_missing(add, fuel, names, None); attention.money_findings(add, result, None)

        blind_fuels = {product_of[pk] for pk in blind}
        for item in entries:
            code, flagged = item['code'], item.get('reading_impossible')
            if code == 'fuel_shortage':
                kind, claimed, true, excused = 'litres', item['litres'], truth[item['tank']]['missing'], item['tank'] in blind
                if item.get('booked_elsewhere') and not item.get('at_least'): true += sum(row['elsewhere'] for pk, row in truth.items() if product_of[pk] == item['product'])
            elif code == 'delivery_shortage':
                kind, claimed, true, excused = 'delivery', item['litres'], 0, item['tank'] in blind or item['tank'] not in truth
            elif code == 'sales_shortfall' and item.get('product'):
                kind, claimed, true, excused = 'sales', item['amount'], short[item['product']], item['product'] in blind_fuels
            elif code == 'sales_shortfall':
                kind, claimed, true, excused = 'station', item['amount'], sum(short.values()), bool(blind)
            elif code == 'cash_shortfall':
                kind, claimed, true, excused = 'cash', item['amount'], gone, False
            else: continue
            kind += ' least' if item.get('at_least') else ' exact'
            seen[kind] = seen.get(kind, 0) + 1
            if flagged:
                seen['flagged'] = seen.get('flagged', 0) + 1; self.assertIn('not possible', item['message'])
            elif not excused:
                self.assertLessEqual(Decimal(claimed), true, (kind, item['message']))
        for row in result['products']:
            if row['pump_shortage_at_least'] is not None and row['product'] not in blind_fuels: self.assertLessEqual(Decimal(row['pump_shortage_at_least']), short[row['product']])
        if (least := result['station']['pump_net_shortage_at_least']) is not None and not blind:
            seen['station figure'] = seen.get('station figure', 0) + 1; self.assertLessEqual(Decimal(least), sum(short.values()))
        for row in fuel['products']:
            if row['raw_shortages'] is not None and row['product'] not in blind_fuels:
                self.assertLessEqual(Decimal(row['raw_shortages']), sum(item['missing'] for pk, item in truth.items() if product_of[pk] == row['product']))
        high = [item for item in entries if item['severity'] == 'high']
        for pk, row in truth.items():
            if pk in unknown:
                self.assertEqual([item['severity'] for item in entries if item['code'] == 'tank_capacity_missing' and item['tank'] == pk], ['low'])
                continue
            for name, value in row['impossible'].items():
                seen[name] = seen.get(name, 0) + 1
                code = 'movement_exceeds_fuel' if name == 'meter' else 'reading_above_capacity'
                self.assertTrue([item for item in high if item['code'] == code and item.get('tank') == pk and Decimal(item['litres']) == value], (name, value, 'is not named'))

    def test_no_claimed_shortage_passes_the_truth_unmarked(self):
        rng, seen = random.Random(20260201), {}
        for number in range(500):
            state = rng.getstate()
            with self.subTest(number=number), transaction.atomic():
                self.one_day(rng, seen); transaction.set_rollback(True)
            # A failing day must not change the days after it.
            rng.setstate(state); rng.seed(rng.random())
        # The comparison means something only if every kind of claim and mistake comes up.
        for name in (*self.IMPOSSIBLE, 'litres exact', 'litres least', 'sales exact', 'sales least', 'station exact', 'station least', 'station figure', 'cash exact', 'cash least', 'flagged'):
            self.assertGreater(seen.get(name, 0), 5, (name, seen))


class ImpossibleInputCase(ThirdReviewCase):
    def two_tanks(self, other='0'):
        """Tank 1 opens at 1,000 L and closes at 800; its nozzle sold 200 L but is typed 20,000. The other holds 30,000 L."""
        full = Tank.objects.create(station=self.station, label='Tank 2', product_type='PMS')
        pump = Pump.objects.create(station=self.station, label='P2', product_type='PMS'); nozzle = Nozzle.objects.create(pump=pump, label='P2N1')
        PumpTankMapping.objects.create(pump=pump, tank=full, effective_from='2026-01-01', recorded_by=self.owner)
        EquipmentSnapshot.objects.update(tank_ids=[self.tank.id, full.id], nozzle_ids=[self.nozzle.id, self.second.id, nozzle.id]); self.capacity('33000')
        self.openings(tank='1000', first='0', second='0')
        VerifiedOpening.objects.create(tank=full, trading_date=DAY, reading='30000', verified_by=self.owner); VerifiedOpening.objects.create(nozzle=nozzle, trading_date=DAY, reading='0', verified_by=self.owner)
        rev = self.patch(self.create(), confirmed_none=['deliveries'], readings=[{'tank': self.tank.id, 'closing': '800'}, {'tank': full.id, 'closing': str(30000 - int(other))},
            {'nozzle': self.nozzle.id, 'closing': '20000'}, {'nozzle': self.second.id, 'closing': '0'}, {'nozzle': nozzle.id, 'closing': other}])
        for row in rev['readings']: self.upload(rev, row['id'])
        self.send(rev)


class ImpossibleInputTests(ImpossibleInputCase):
    def test_impossible_delivery_leaves_only_the_impossible_reading(self):
        # 12,400 + 2,400 - 700 = 14,100: nothing is missing. The delivery is typed 240,000.
        self.capacity('33000'); self.openings(tank='12400', first='0', second='0')
        self.pumps_and_tank(tank='14100', first='700', second='0', deliveries=[{'tank': self.tank.id, 'delivery_date': DAY, 'purchased': '240000', 'received': '240000'}])
        self.cash_only('630000', '630000')
        item, = [row for row in self.attention() if row['severity'] in ('high', 'medium')]
        self.assertEqual((item['code'], item['reading'], item['severity']), ('reading_above_capacity', 'delivery', 'high')); self.money_is(item['litres'], '240000')
        result = self.physical(); tank = result['tank_groups'][0]
        self.assertIsNone(tank['raw_difference']); self.assertIsNone(result['products'][0]['raw_shortages']); self.assertIsNone(result['station_totals']['raw_shortages'])
        self.assertIn('Delivery exceeds historical tank capacity.', tank['reasons']); self.assertNotIn(('raw_physical', str(self.tank.id)), self.alerts())

    def test_impossible_meter_is_measured_against_its_own_tank(self):
        self.two_tanks(); self.cash_only('180000', '180000', extra=[{'classification': 'other', 'amount': '1'}])
        self.assertEqual(self.found('sales_shortfall'), []); self.assertIsNone(self.result()['products'][0]['pump_shortage_at_least'])
        item, = self.found('movement_exceeds_fuel')
        self.assertEqual((item['severity'], item['tank']), ('high', self.tank.id)); self.money_is(item['litres'], '20000'); self.money_is(item['moved_litres'], '1000')
        self.assertIn(self.tank.label, item['message']); self.assertIn(('stock_movement', str(self.tank.id)), self.alerts())

    def test_the_other_tanks_shortage_is_still_proved(self):
        # Tank 2 pumped 1,000 L x 900 = 900,000; 180,000 + 1 is recorded for all petrol: 719,999 is certain.
        self.two_tanks('1000'); self.cash_only('180000', '180000', extra=[{'classification': 'other', 'amount': '1'}])
        item, = self.found('sales_shortfall'); self.money_is(item['amount'], '719999'); self.assertTrue(item['at_least']); self.assertNotIn('reading_impossible', item)

    def test_exact_figures_on_an_impossible_meter_are_kept_and_marked(self):
        self.two_tanks(); self.cash_only('180000', '180000')
        # 20,000 x 900 - 180,000 = 17,820,000.
        item, = self.found('sales_shortfall'); self.money_is(item['amount'], '17820000')
        self.assertEqual((item['severity'], item['reading_impossible']), ('high', True)); self.assertIn('not possible', item['message']); self.assertIn('cannot be relied on', item['message'])
        over, = self.found('fuel_excess'); self.assertTrue(over['reading_impossible']); self.assertIn('cannot be relied on', over['message'])
        self.assertTrue(self.alerts()[('pump_financial', 'PMS')].details['reading_impossible'])
        self.assertTrue(self.result()['products'][0]['reading_impossible']); self.assertTrue(self.result()['station']['reading_impossible'])

    def test_period_report_lists_the_day(self):
        self.two_tanks(); self.cash_only('180000', '180000'); self.as_owner()
        for params, dates in (({}, [DAY]), ({'product': 'PMS'}, [DAY])):
            answer = self.api.get('/api/station/reports/periods/', {'start': DAY, 'end': DAY, 'group': 'daily', **params})
            self.assertEqual(answer.status_code, 200, answer.data); self.assertEqual(answer.data['results'][0]['reading_impossible_dates'], dates)

    def test_mistyped_quantity_bought_is_marked(self):
        # 100 L bought and received; 100,000 typed as bought.
        self.capacity(); self.openings(tank='1000', first='0', second='0')
        self.pumps_and_tank(tank='600', first='500', second='0', deliveries=[{'tank': self.tank.id, 'delivery_date': DAY, 'purchased': '100000', 'received': '100'}])
        item, = self.found('delivery_shortage'); self.money_is(item['litres'], '99900'); self.assertTrue(item['reading_impossible'])
        named, = self.found('reading_above_capacity'); self.money_is(named['litres'], '100000'); self.assertEqual(named['reading'], 'delivery')
        self.money_is(self.physical()['tank_groups'][0]['raw_difference'], '0')

    def test_missing_capacity_is_told_once_per_tank(self):
        self.small(tank='500', sold='500'); self.cash_only('450000', '450000')
        item, = self.attention(); self.assertEqual((item['code'], item['severity'], item['tank']), ('tank_capacity_missing', 'low', self.tank.id))
        self.capacity(); self.recalculate(); self.assertEqual(self.attention(), [])


class ExportTests(ImpossibleInputCase):
    """A printed or downloaded report says beside each figure when it cannot be relied on."""

    def setUp(self):
        super().setUp(); self.two_tanks(); self.cash_only('180000', '180000'); self.as_owner()

    def rows(self, export, **params):
        """Every row of the export: cells for a workbook, unwrapped text for a PDF."""
        answer = self.api.get('/api/station/exports/period-report/', {'export_format': export, **params})
        self.assertEqual(answer.status_code, 200)
        if export == 'pdf': return ' '.join(re.sub(r'\\([()\\])', r'\1', line) for line in re.findall(r'^\((.*)\) Tj', answer.content.decode('latin-1'), re.M))
        with ZipFile(BytesIO(answer.content)) as archive: sheet = ElementTree.fromstring(archive.read('xl/worksheets/sheet1.xml'))
        name = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
        return [[cell.findtext(f'{name}is/{name}t') or '' for cell in row] for row in sheet.iter(f'{name}row')]

    DATES = {'start': DAY, 'end': NEXT, 'group': 'custom'}
    DOUBTED = f'Not reliable: rests on an impossible meter reading on {DAY}.'

    def test_period_workbook(self):
        rows = self.rows('xlsx', **self.DATES)
        self.assertIn(['Read the notes: some totals in this report are incomplete or not reliable.'], rows)
        notes = [row[2] for row in rows if row[1:2] == ['Note']]
        self.assertEqual(notes, [f'Impossible meter reading on {DAY}. Totals that use pump figures for these dates are marked not reliable.',
                                 f'Records are missing or need review for 1 of 2 days: {NEXT}. Totals marked incomplete leave days out.'])
        metrics = {row[1]: row for row in rows if len(row) == 8 and row[1].startswith(('financial.', 'physical.', 'cash.'))}
        # 20,000 x 900 - 180,000 = 17,820,000 on the one known day.
        self.money_is(metrics['financial.pump_shortages'][4], '17820000')
        self.assertEqual(metrics['financial.pump_shortages'][2:4] + metrics['financial.pump_shortages'][5:], ['False', 'unavailable', '1', '2', f'{self.DOUBTED} Incomplete: 1 of 2 days known.'])
        for name in ('financial.pump_revenue', 'financial.pump_net_discrepancy', 'physical.pump_movement', 'physical.raw_excesses'): self.assertIn(self.DOUBTED, metrics[name][7], name)
        for name in ('financial.accounted_revenue', 'cash.gross_cash_sales', 'physical.tank_movement'): self.assertEqual(metrics[name][7], 'Incomplete: 1 of 2 days known.', name)
        series = {row[1]: row[-1] for row in rows if len(row) == 10 and row[2] == 'ordinary'}
        self.assertEqual((series['platform_pump_revenue'], series['accounted_revenue']), (self.DOUBTED, ''))

    def test_period_pdf(self):
        text = self.rows('pdf', **self.DATES)
        for part in ('Read the notes: some totals in this report are incomplete or not reliable.', f'Impossible meter reading on {DAY}.', f'need review for 1 of 2 days: {NEXT}.',
                     f'| 1 | 2 | {self.DOUBTED} Incomplete: 1 of 2 days known.'): self.assertIn(part, text)

    def test_period_json_and_a_fuel_that_is_not_affected(self):
        def period(**params): return self.api.get('/api/station/reports/periods/', {**self.DATES, **params}).data['results'][0]
        report = period()
        self.assertEqual(report['metrics']['financial.pump_revenue']['reading_impossible_dates'], [DAY]); self.assertNotIn('reading_impossible_dates', report['metrics']['financial.accounted_revenue'])
        self.assertEqual(len(report['notes']), 2)
        diesel = period(product='AGO')
        self.assertEqual((diesel['reading_impossible_dates'], len(diesel['notes'])), ([], 1))

    def test_complete_reliable_period_has_no_note(self):
        StageReading.objects.filter(nozzle=self.nozzle).update(closing='200'); self.recalculate(); self.as_owner()
        rows = self.rows('xlsx', start=DAY, end=DAY, group='daily')
        self.assertEqual([row for row in rows if row[1:2] == ['Note'] or row[0].startswith('Read the notes')], [])
        self.assertEqual({row[7] for row in rows if len(row) == 8 and row[1] == 'financial.pump_revenue'}, {''})

    def test_alert_and_inventory_exports(self):
        self.alerts()
        row, = [row for row in self.rows('xlsx', report_type='alerts', kind='pump_financial') if row[1:3] == ['pump_financial', 'PMS']]
        self.assertEqual(row[-1], 'Not reliable: the figure rests on an impossible meter reading.')
        self.assertIn('| Not reliable: the figure rests on an impossible meter reading.', self.rows('pdf', report_type='alerts', kind='pump_financial'))
        StageReading.objects.filter(tank=self.tank).update(closing='90000')
        stock = {row[0]: row[-1] for row in self.rows('xlsx', report_type='inventory')}
        self.assertEqual(stock[str(self.tank.id)], "Not reliable: the closing reading is above the tank's capacity.")
        self.assertIn("Not reliable: the closing reading is above the tank's capacity.", self.rows('pdf', report_type='inventory'))
        self.capacity(None)
        self.assertIn('No capacity was recorded for this date, so an impossible reading cannot be caught.', {row[-1] for row in self.rows('xlsx', report_type='inventory')})

    def test_audit_result_carries_the_note(self):
        from daily_ops.api.financial_resolution import resolution_detail
        saved = FinancialCalculation.objects.get(current=True)
        row = FinancialAmbiguityResolution(station=self.station, revision=saved.financial_revision, previous_calculation=saved, request_key=uuid4(), decisions=[])
        self.assertEqual(resolution_detail(row)['financial_impact']['before']['note'], 'Not reliable: pump figures rest on an impossible meter reading.')
