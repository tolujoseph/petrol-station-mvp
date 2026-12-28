"""Create isolated local integration scenarios using the public write paths."""
from uuid import NAMESPACE_URL, uuid5

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from rest_framework.test import APIClient

from daily_ops.models import Organization, OrganizationMembership, Station, StationAssignment, User


class Command(BaseCommand):
    help = 'Create local demo tenants, login accounts and trading-day scenarios.'

    @transaction.atomic
    def handle(self, *args, **options):
        if not settings.DEBUG or connection.vendor != 'sqlite':
            raise CommandError('Demo data requires a debug SQLite database.')
        if Organization.objects.exists() or Station.objects.exists() or User.objects.exists():
            raise CommandError('Use a freshly migrated, empty SQLite database.')

        north = Organization.objects.create(name='Demo North Fuels')
        south = Organization.objects.create(name='Demo South Fuels')
        central = Station.objects.create(name='Demo Central', organization=north)
        east = Station.objects.create(name='Demo East', organization=north)
        coast = Station.objects.create(name='Demo Coast', organization=south)
        legacy = Station.objects.create(name='Demo Unassigned')
        password = 'demo-local-password'

        def account(name, role, station, *additional):
            user = User.objects.create_user(username=name, password=password, role=role, station=station)
            for assigned in (station, *additional):
                if assigned.organization_id is not None:
                    OrganizationMembership.objects.get_or_create(
                        organization=assigned.organization, user=user, defaults={'role': role}
                    )
                    StationAssignment.objects.create(station=assigned, user=user, role=role)
            user.refresh_from_db()
            return user

        owner = account('demo_owner', 'owner', central, east)
        manager = account('demo_manager', 'manager', central)
        account('demo_reviewer', 'supervisor', central)
        account('demo_other_owner', 'owner', coast)
        account('demo_legacy_manager', 'manager', legacy)
        User.objects.create_superuser(username='demo_platform_admin', password=password)

        client = APIClient()
        client.force_authenticate(manager)

        def write(method, path, body, status):
            response = getattr(client, method)(path, body, format='json', HTTP_HOST='localhost')
            if response.status_code != status:
                raise CommandError(f'Demo setup failed at {path}: HTTP {response.status_code}: {response.data}')
            return response.data

        day = '/api/trading-days/2026-01-02/'
        draft = write('post', day + 'financial/draft/', {}, 201)
        revision = f'/api/stage-revisions/{draft["id"]}/'
        edited = write('patch', revision, {
            'expected_version': draft['version'],
            'financial_facts': [
                {'classification': 'gross_cash_sales', 'amount': '100.00', 'product_unknown': True},
                {'classification': 'actual_remaining_cash', 'amount': '100.00'},
            ],
            'confirmed_none': ['pos_sales', 'sales_transfer', 'credit_sales', 'expense'],
        }, 200)
        write('post', revision + 'submit/', {'expected_version': edited['version']}, 200)
        write('post', '/api/trading-days/2026-01-03/financial/draft/', {}, 201)
        key = str(uuid5(NAMESPACE_URL, 'petrol-station/frontend-demo/deposit'))
        write('post', '/api/station/bank-deposits/', {
            'idempotency_key': key, 'deposit_date': '2026-01-05', 'amount': '50.00',
            'bank_account': 'demo-account', 'reference': 'DEMO-001',
            'allocations': [{'trading_date': '2026-01-02', 'amount': '50.00'}],
        }, 201)

        client.force_authenticate(owner)
        write('post', '/api/station/alerts/', {'start': '2026-01-01', 'end': '2026-01-03'}, 200)
        write('post', '/api/station/accounting-months/2025-12/', {
            'action': 'close', 'reason': 'Demo closed period', 'allow_incomplete': True,
            'idempotency_key': str(uuid5(NAMESPACE_URL, 'petrol-station/frontend-demo/closure')),
        }, 201)
        self.stdout.write('Demo data created. See FRONTEND_INTEGRATION.md for accounts and dates.')
