"""One petrol station with known readings and money, worked out by hand.

Tank 20,000 L to 24,950 L with 9,950 L received (10,000 L bought): 5,000 L left.
Nozzles 1,000 to 3,600 and 500 to 2,700: 4,800 L pumped. A generator took 50 L
straight from the tank. Selling N900, landing N800, calibration 0.0425.
Cash 2,000,000, POS 1,800,000, transfer 480,000, cash expense 30,000, counted 1,965,000.
"""
from rest_framework.test import APIClient
from daily_ops.models import (EquipmentSnapshot, Nozzle, ProductPrice, ProductReconciliationSettings, StageRevision,
                              VerifiedOpening)
from daily_ops.tests import test_stages_api

DAY = '2026-02-01'
NO_SALES = ['pos_sales', 'sales_transfer', 'credit_sales', 'expense']


class PetrolStation:
    create = test_stages_api.StageAPITests.create
    patch = test_stages_api.StageAPITests.patch
    upload = test_stages_api.StageAPITests.upload

    def setUp(self):
        test_stages_api.StageAPITests.setUp(self)
        self.second = Nozzle.objects.create(pump=self.pump, label='N2')
        EquipmentSnapshot.objects.filter(station=self.station).update(nozzle_ids=[self.nozzle.id, self.second.id])
        self.station.operational_cutover = DAY
        self.station.save(update_fields=['operational_cutover'])
        self.station.refresh_from_db()
        ProductReconciliationSettings.objects.create(station=self.station, product_type='PMS', effective_from='2026-01-01',
                                                     created_by=self.owner)
        for kind, amount in (('selling', 900), ('landing', 800)):
            ProductPrice.objects.create(station=self.station, product_type='PMS', kind=kind, amount=amount,
                                        effective_from='2026-01-01', created_by=self.owner)

    def openings(self, tank='20000', first='1000', second='500'):
        for equipment, reading in (({'tank': self.tank}, tank), ({'nozzle': self.nozzle}, first), ({'nozzle': self.second}, second)):
            VerifiedOpening.objects.create(trading_date=DAY, reading=reading, verified_by=self.owner, **equipment)

    def send(self, rev, status=200):
        response = self.api.post(f'/api/stage-revisions/{rev["id"]}/submit/', {'expected_version': rev['version']}, format='json')
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def pumps_and_tank(self, day=DAY, tank='24950', first='3600', second='2700', **extra):
        rev = self.create(day)
        if day == DAY and not extra:
            extra = {'deliveries': [{'tank': self.tank.id, 'delivery_date': DAY, 'purchased': '10000', 'received': '9950'}],
                     'movements': [{'tank': self.tank.id, 'kind': 'generator', 'quantity': '50', 'through_nozzle': False}]}
        rev = self.patch(rev, readings=[{'tank': self.tank.id, 'closing': tank}, {'nozzle': self.nozzle.id, 'closing': first},
                                        {'nozzle': self.second.id, 'closing': second}],
                         **(extra or {'confirmed_none': ['deliveries']}))
        for reading in rev['readings']:
            self.upload(rev, reading['id'])
        return self.send(rev)

    def sales_facts(self, fuel=None, paid='cash'):
        fuel = {'product_type': 'PMS'} if fuel is None else fuel
        return [{'classification': 'gross_cash_sales', 'amount': '2000000', **fuel},
                {'classification': 'pos_sales', 'amount': '1800000', **fuel},
                {'classification': 'sales_transfer', 'amount': '480000', **fuel},
                {'classification': 'expense', 'amount': '30000', 'payment_method': paid, 'description': 'Generator repair'},
                {'classification': 'actual_remaining_cash', 'amount': '1965000'}]

    def money(self, day=DAY, facts=None, none=('credit_sales',), **kwargs):
        rev = self.create(day, 'financial')
        rev = self.patch(rev, financial_facts=facts or self.sales_facts(**kwargs), confirmed_none=list(none))
        return self.send(rev)

    def cash_only(self, amount, counted, day=DAY, none=NO_SALES, extra=()):
        return self.money(day, [{'classification': 'gross_cash_sales', 'amount': amount, 'product_type': 'PMS'},
                                {'classification': 'actual_remaining_cash', 'amount': counted}, *extra], none)

    def result(self, day=DAY, kind='financial-reconciliation', **params):
        # Managers cannot read results that hold expected sales, so read as the owner.
        viewer = APIClient(); viewer.force_authenticate(self.owner)
        return viewer.get(f'/api/trading-days/{day}/{kind}/', params).data

    def physical(self, day=DAY):
        return self.result(day, 'physical')

    def as_owner(self):
        self.api.force_authenticate(self.owner)

    def as_manager(self):
        self.api.force_authenticate(self.manager)

    def attention(self, day=DAY, **params):
        self.as_owner()
        data = self.api.get('/api/station/oversight/daily/', {'start': day, 'end': day, **params})
        self.assertEqual(data.status_code, 200, data.data)
        self.as_manager()
        return data.data['results'][0]['attention']

    def codes(self, day=DAY, **params):
        return [item['code'] for item in self.attention(day, **params)]

    def change_price(self, amount, reason='Pump price board corrected', effective='2026-01-01', status=201, **extra):
        self.as_owner()
        from daily_ops.models import ProductPrice as Price
        latest = Price.objects.filter(station=self.station, product_type='PMS', kind='selling', effective_from=effective).order_by('-id').first()
        body = {'product_type': 'PMS', 'kind': 'selling', 'amount': amount, 'effective_from': effective, 'reason': reason, **extra}
        if latest: body['expected_revision'] = latest.id
        response = self.api.post('/api/station/prices/', body, format='json')
        self.assertEqual(response.status_code, status, response.data)
        self.as_manager()
        return response.data

    def official(self, day=DAY, stage='financial'):
        return StageRevision.objects.filter(day__station=self.station, day__trading_date=day, stage=stage, status='submitted').latest('id')
