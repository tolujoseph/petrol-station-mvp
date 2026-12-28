"""Create local demo data so the frontend works on a fresh database.

Safe to re-run: existing records are reused and demo passwords are reset.
For local development only.
"""

import os
import random
from datetime import date, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction
from django.test import Client

from daily_ops.models import (
    DailyEntry,
    DailyResult,
    FuelDelivery,
    Pump,
    ProductSettings,
    ReconciliationSettings,
    Station,
    Tank,
    User,
)

DEMO_STATION = "Javeln Ikeja Forecourt"
DEMO_PASSWORD = os.environ.get("DEMO_PASSWORD", "demo12345")

PUMPS = [("Pump 1", "PMS"), ("Pump 2", "PMS"), ("Pump 3", "AGO")]
TANKS = [("Tank A", "PMS"), ("Tank B", "AGO")]
USERS = [
    # username, role, is_superuser
    ("manager", User.Role.MANAGER, False),
    ("owner", User.Role.OWNER, False),
    ("admin", User.Role.MANAGER, True),
]


class Command(BaseCommand):
    help = "Seed a demo station, pumps, tanks, settings, login users and recent history for local development."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=14, help="Days of submitted history to create (0 to skip).")

    def handle(self, *args, **options):
        station, _ = Station.objects.get_or_create(
            name=DEMO_STATION, defaults={"location": "Ikeja, Lagos"}
        )
        for label, product in PUMPS:
            Pump.objects.get_or_create(station=station, label=label, defaults={"product_type": product})
        for label, product in TANKS:
            Tank.objects.get_or_create(station=station, label=label, defaults={"product_type": product})

        for username, role, superuser in USERS:
            user, _ = User.objects.get_or_create(username=username)
            user.station = station
            user.role = role
            user.is_staff = superuser or user.is_staff
            user.is_superuser = superuser or user.is_superuser
            user.set_password(DEMO_PASSWORD)
            user.save()

        self.seed_settings(station)
        if options["days"] > 0:
            self.seed_history(station, options["days"])

        self.stdout.write(self.style.SUCCESS(f"Demo data ready for '{station.name}'."))
        self.stdout.write(f"Logins (password: {DEMO_PASSWORD}): manager, owner, admin (Django admin access)")

    def seed_settings(self, station):
        start = date.today() - timedelta(days=365)
        for product, price, cost in [("PMS", "617.00", "560.00"), ("AGO", "1100.00", "1020.00")]:
            ProductSettings.objects.get_or_create(
                station=station, product_type=product, effective_from=start,
                defaults={"selling_price": Decimal(price), "landing_cost": Decimal(cost)},
            )
        ReconciliationSettings.objects.get_or_create(station=station, effective_from=start)

    @transaction.atomic
    def seed_history(self, station, days):
        """Create clearly synthetic stage facts through the supported APIs."""
        from io import BytesIO
        from uuid import uuid4
        from PIL import Image, ImageDraw
        from django.core.files.uploadedfile import SimpleUploadedFile
        from daily_ops.models import Nozzle, StageRevision
        if StageRevision.objects.filter(day__station=station, status='submitted').exists():
            self.stdout.write("Stage history already present, skipping.")
            return
        owner = User.objects.get(username='owner')
        manager = User.objects.get(username='manager')
        pumps = list(Pump.objects.filter(station=station, active=True))
        tanks = list(Tank.objects.filter(station=station, active=True))
        nozzles = [Nozzle.objects.get_or_create(pump=pump, label='Demo nozzle')[0] for pump in pumps]
        client = Client()
        host = {'HTTP_HOST':'localhost'}
        start = date.today() - timedelta(days=days + 1)
        for offset in range(days + 1):
            day = start + timedelta(days=offset)
            client.force_login(owner)
            config = {'nozzle_ids':[n.id for n in nozzles], 'tank_ids':[t.id for t in tanks], 'reason':'Synthetic demo data; equipment exists only for this demonstration.'}
            response = client.post(f'/api/trading-days/{day}/equipment-resolution/', config, content_type='application/json', **host)
            if response.status_code != 201:
                raise RuntimeError(f'Demo equipment verification failed: {response.content.decode()}')
            client.force_login(manager)
            response = client.post(f'/api/trading-days/{day}/operational/draft/', {}, content_type='application/json', **host)
            if response.status_code != 201:
                raise RuntimeError(f'Demo draft failed: {response.content.decode()}')
            draft = response.json()
            readings = ([{'nozzle':n.id, 'closing':str(100000 + 1000*offset)} for n in nozzles] +
                        [{'tank':t.id, 'closing':str(30000 - 100*(offset % 100))} for t in tanks])
            response = client.patch(f'/api/stage-revisions/{draft["id"]}/', {'expected_version':draft['version'], 'readings':readings, 'confirmed_none':['deliveries'], 'notes':'Synthetic demo readings.'}, content_type='application/json', **host)
            if response.status_code != 200:
                raise RuntimeError(f'Demo readings failed: {response.content.decode()}')
            draft = response.json()
            for reading in draft['readings']:
                image = Image.new('RGB', (240, 80), 'white')
                ImageDraw.Draw(image).text((10, 20), 'SYNTHETIC DEMO', fill='black')
                buffer = BytesIO()
                image.save(buffer, format='PNG')
                response = client.post(f'/api/stage-revisions/{draft["id"]}/evidence/', {
                    'reading': reading['id'],
                    'reading_revision': reading['closing_revision'],
                    'idempotency_key': str(uuid4()),
                    'image': SimpleUploadedFile('demo.png', buffer.getvalue(), content_type='image/png'),
                }, **host)
                if response.status_code != 201:
                    raise RuntimeError(f'Demo evidence failed: {response.content.decode()}')
            response = client.post(f'/api/stage-revisions/{draft["id"]}/submit/', {'expected_version':draft['version']}, content_type='application/json', **host)
            if response.status_code != 200:
                raise RuntimeError(f'Demo submission failed: {response.content.decode()}')
            response = client.post(f'/api/trading-days/{day}/financial/draft/', {}, content_type='application/json', **host)
            draft = response.json()
            response = client.patch(f'/api/stage-revisions/{draft["id"]}/', {'expected_version':draft['version'], 'financial_facts':[{'classification':'gross_cash_sales','amount':'0','product_unknown':True}, {'classification':'actual_remaining_cash','amount':'0'}], 'confirmed_none':['pos_sales','sales_transfer','credit_sales','expense'], 'notes':'Synthetic demo figures.'}, content_type='application/json', **host)
            draft = response.json()
            response = client.post(f'/api/stage-revisions/{draft["id"]}/submit/', {'expected_version':draft['version']}, content_type='application/json', **host)
            if response.status_code != 200:
                raise RuntimeError(f'Demo financial submission failed: {response.content.decode()}')
        self.stdout.write(f"Created {days + 1} days of synthetic submitted stage history.")
