from concurrent.futures import ThreadPoolExecutor
from datetime import date
from io import BytesIO
from threading import Barrier
from unittest import skipUnless
from zipfile import ZipFile

from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase

from daily_ops.models import (
    HistoricalAttemptEvent, HistoricalImport, HistoricalSourceCell, NotificationOutbox, Organization,
    OrganizationMembership, Station, StationAssignment, User,
)
from daily_ops.services.historical_import import apply, digest, prepare


def synthetic_workbook():
    output = BytesIO()
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    headers = ['date', 'opening', 'added stock', 'closing', 'pump sales', 'pump price', 'gross sales']
    labels = ''.join(f'<c r="{letter}2" t="inlineStr"><is><t>{label}</t></is></c>'
                     for letter, label in zip('ABCDEFG', headers))
    values = ''.join(f'<c r="{letter}3"><v>{value}</v></c>'
                     for letter, value in zip('ABDEFG', [1, 3000, 2400, 635, 1290, 819151]))
    with ZipFile(output, 'w') as archive:
        archive.writestr('xl/workbook.xml', f'<workbook xmlns="{ns}" xmlns:r="{rel}"><sheets>'
                         '<sheet name="pms" r:id="r1"/></sheets></workbook>')
        archive.writestr('xl/_rels/workbook.xml.rels',
                         '<Relationships><Relationship Id="r1" Target="worksheets/sheet.xml"/></Relationships>')
        archive.writestr('xl/worksheets/sheet.xml', f'<worksheet xmlns="{ns}"><sheetData>'
                         f'<row r="2">{labels}</row><row r="3">{values}</row></sheetData></worksheet>')
    return output.getvalue()


class HistoricalFixture:
    def setUp(self):
        organization = Organization.objects.create(name='Test organisation')
        self.station = Station.objects.create(name='Test station', organization=organization)
        self.owner = User.objects.create_user(username='test-owner', role='owner')
        OrganizationMembership.objects.create(organization=organization, user=self.owner, role='owner')
        StationAssignment.objects.create(station=self.station, user=self.owner, role='owner')
        self.day = date(2026, 9, 1)
        self.sources = [('financial transaction of September 2026.xlsx', synthetic_workbook())]


class HistoricalImportTests(HistoricalFixture, TestCase):
    def test_dry_run_preserves_missing_and_numeric_difference(self):
        plan, _, results, _ = prepare(self.station, self.day, self.day, self.sources)
        self.assertEqual(HistoricalImport.objects.count(), 0)
        metrics = results[(self.day, 'pms')]['metrics']
        self.assertIsNone(metrics['raw_stock_movement']['value'])
        self.assertEqual(metrics['reported_price_pump_revenue']['value'], '819150')
        self.assertEqual(metrics['reported_price_pump_revenue']['difference'], '-1')
        batch, created = apply(self.station, self.owner, self.day, self.day, self.sources, digest(plan), '')
        self.assertTrue(created)
        self.assertEqual(bytes(batch.workbooks.get().content), self.sources[0][1])
        self.assertIsNone(HistoricalSourceCell.objects.get(coordinate='C3').source['value'])
        self.assertEqual(NotificationOutbox.objects.count(), 0)
        same, created = apply(self.station, self.owner, self.day, self.day, self.sources, digest(plan), '')
        self.assertEqual(same, batch)
        self.assertFalse(created)
        self.assertEqual(list(HistoricalAttemptEvent.objects.order_by('pk').values_list('outcome', flat=True)),
                         ['started', 'published', 'started', 'retried'])

    def test_stale_plan_has_no_writes(self):
        with self.assertRaisesMessage(ValueError, 'Stale plan'):
            apply(self.station, self.owner, self.day, self.day, self.sources, 'x' * 64, '')
        self.assertEqual(HistoricalImport.objects.count(), 0)
        event = HistoricalAttemptEvent.objects.get(outcome='rejected')
        self.assertEqual(event.failure_category, 'validation')
        self.assertEqual(event.station_id, self.station.pk)

    def test_legacy_conflict_makes_reviewed_plan_stale_and_excludes_rollup(self):
        from rest_framework.test import APIClient

        from daily_ops.models import DailyEntry

        plan, _, _, _ = prepare(self.station, self.day, self.day, self.sources)
        DailyEntry.objects.create(station=self.station, entry_date=self.day, manager=self.owner)
        with self.assertRaisesMessage(ValueError, 'Stale plan'):
            apply(self.station, self.owner, self.day, self.day, self.sources, digest(plan), '')
        plan, _, _, _ = prepare(self.station, self.day, self.day, self.sources)
        batch, _ = apply(self.station, self.owner, self.day, self.day, self.sources, digest(plan), '')
        self.assertTrue(batch.versions.get().result['ordinary_overlap'])
        client = APIClient()
        client.force_authenticate(self.owner)
        report = client.get('/api/station/historical/', {'start': self.day, 'end': self.day},
                            HTTP_X_STATION_ID=str(self.station.pk)).json()
        self.assertTrue(report['results'][0]['ordinary_overlap'])
        coverage = report['periods'][0]['coverage']['reported_price_pump_revenue']
        self.assertEqual(coverage['available'], 1)
        self.assertEqual(coverage['known_subtotal'], '819150')

    def test_rollback_preserves_no_partial_import(self):
        from unittest.mock import patch

        plan, _, _, _ = prepare(self.station, self.day, self.day, self.sources)
        with patch('daily_ops.services.historical_import.HistoricalSourceCell.objects.bulk_create',
                   side_effect=RuntimeError('injected write failure')):
            with self.assertRaisesMessage(RuntimeError, 'injected write failure'):
                apply(self.station, self.owner, self.day, self.day, self.sources, digest(plan), '')
        self.assertEqual(HistoricalImport.objects.count(), 0)
        event = HistoricalAttemptEvent.objects.get(outcome='failed')
        self.assertEqual(event.failure_category, 'publication')
        self.assertEqual(len(event.source_digest), 64)

    def test_station_permission_and_export_formats(self):
        from rest_framework.test import APIClient

        plan, _, _, _ = prepare(self.station, self.day, self.day, self.sources)
        batch, _ = apply(self.station, self.owner, self.day, self.day, self.sources, digest(plan), '')
        client = APIClient()
        client.force_authenticate(self.owner)
        for export_format, signature in [('xlsx', b'PK'), ('pdf', b'%PDF'), ('csv', b'Date'), ('json', b'{')]:
            response = client.get('/api/station/historical/', {
                'start': str(self.day), 'end': str(self.day), 'export_format': export_format,
            }, HTTP_X_STATION_ID=str(self.station.pk))
            self.assertEqual(response.status_code, 200, getattr(response, 'data', ''))
            self.assertTrue(response.content.startswith(signature))
        other = User.objects.create_user(username='foreign-owner', role='owner')
        client.force_authenticate(other)
        response = client.get('/api/station/historical/', {'batch': batch.pk}, HTTP_X_STATION_ID=str(self.station.pk))
        self.assertEqual(response.status_code, 403)

    def test_review_decisions_create_new_version_with_shared_arithmetic(self):
        from decimal import Decimal

        from daily_ops.models import HistoricalProductVersion, ProductPrice, ProductReconciliationSettings

        ProductReconciliationSettings.objects.create(
            station=self.station, product_type='PMS', effective_from=self.day, created_by=self.owner, calibration_rate=Decimal('0.0425'),
        )
        ProductPrice.objects.create(
            station=self.station, product_type='PMS', effective_from=self.day,
            kind=ProductPrice.Kind.SELLING, amount=Decimal('1290'),
        )
        plan, _, _, _ = prepare(self.station, self.day, self.day, self.sources)
        first, _ = apply(self.station, self.owner, self.day, self.day, self.sources, digest(plan), '')
        decisions = [
            {'date': str(self.day), 'product': 'pms', 'field': field, 'value': '0', 'evidence': 'Synthetic evidence'}
            for field in ('received litres', 'non-sales litres')
        ]
        plan, _, _, _ = prepare(self.station, self.day, self.day, self.sources, 'Synthetic review', decisions)
        batch, _ = apply(self.station, self.owner, self.day, self.day, self.sources, digest(plan),
                         'Synthetic review', decisions)
        version = batch.versions.get()
        self.assertEqual(version.predecessor_id, first.versions.get().pk)
        self.assertEqual(HistoricalProductVersion.objects.filter(successor__isnull=True).count(), 1)
        self.assertEqual(Decimal(version.result['metrics']['platform_expected_volume']['value']), Decimal('625.5'))
        self.assertEqual(Decimal(version.result['metrics']['platform_expected_revenue']['value']), Decimal('806895'))
        self.assertIsNone(version.result['metrics']['platform_sales_fuel_cost']['value'])
        correction = [{'date': str(self.day), 'product': 'pms', 'field': 'opening litres',
                       'value': '3100', 'evidence': 'Corrected inventory sheet'}]
        plan, _, _, _ = prepare(self.station, self.day, self.day, self.sources, 'Opening correction', correction)
        next_batch, _ = apply(self.station, self.owner, self.day, self.day, self.sources, digest(plan),
                              'Opening correction', correction)
        next_version = next_batch.versions.get()
        self.assertEqual(next_version.predecessor_id, version.pk)
        self.assertEqual(next_version.result['inputs']['opening']['value'], '3000')
        self.assertEqual(Decimal(next_version.result['metrics']['platform_expected_volume']['value']), Decimal('729.75'))
        version.refresh_from_db()
        self.assertEqual(Decimal(version.result['metrics']['platform_expected_volume']['value']), Decimal('625.5'))



@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL station locks.')
class HistoricalConcurrencyTests(HistoricalFixture, TransactionTestCase):
    def test_same_plan_concurrent_applies_publish_one_version(self):
        plan, _, _, _ = prepare(self.station, self.day, self.day, self.sources)
        reviewed_digest = digest(plan)
        ready = Barrier(2)

        def run():
            close_old_connections()
            try:
                ready.wait(timeout=10)
                return apply(self.station, self.owner, self.day, self.day, self.sources, reviewed_digest, '')[1]
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(run) for _ in range(2)]
            self.assertEqual(sorted(call.result(timeout=15) for call in calls), [False, True])
        self.assertEqual(HistoricalImport.objects.count(), 1)


class HistoricalProjectionTests(TestCase):
    def test_ordinary_value_wins_per_metric_and_product(self):
        from types import SimpleNamespace
        from daily_ops.api.historical_projection import project_day, project_period

        def metric(value, basis='reported_input_arithmetic'):
            return {'value': value, 'basis': basis}

        histories = {
            'PMS': SimpleNamespace(batch_id=1, result={'metrics': {
                'raw_stock_movement': metric('20'),
                'expected_revenue_if_no_non_sales_consumption': metric('30', 'conditional'),
            }}),
            'AGO': SimpleNamespace(batch_id=1, result={'metrics': {'raw_stock_movement': metric('40')}}),
        }
        ordinary = SimpleNamespace(pk=1, payload={'products': [{'product': 'PMS', 'tank_movement': '0'}]})
        projection = project_day(histories, ordinary, None)
        self.assertEqual(projection['PMS']['selected']['raw_stock_movement']['value'], '0')
        self.assertEqual(projection['PMS']['historical']['raw_stock_movement']['value'], '20')
        self.assertEqual(projection['AGO']['selected']['raw_stock_movement']['value'], '40')
        coverage = project_period([projection], 2)['raw_stock_movement']
        self.assertFalse(coverage['comparable'])
        self.assertEqual(coverage['available'], 2)
        self.assertEqual(len(coverage['series']), 2)

    def test_formula_requires_safe_literal_aggregate_and_matching_cache(self):
        from daily_ops.services.historical_import import number

        cell = {'field': 'closing', 'type': 'n', 'value': '25', 'formula': {'text': '15+10'}}
        self.assertEqual(number(cell), 25)
        self.assertIsNone(number({**cell, 'value': '26'}))
        self.assertIsNone(number({**cell, 'formula': {'text': 'D1+10'}}))

    def test_raw_gap_is_selected_as_coherent_pair_and_original_is_retained(self):
        from types import SimpleNamespace
        from daily_ops.api.historical_projection import project_day, project_period

        history = SimpleNamespace(batch_id=1, result={'metrics': {
            'raw_stock_movement': {'value': '200', 'basis': 'reported_input_arithmetic'},
            'reported_pump_volume': {'value': '220', 'basis': 'recorded'},
            'raw_pump_minus_stock': {'value': '20', 'basis': 'reported_input_arithmetic'},
        }})
        row = {'product': 'AGO', 'tank_movement': '190', 'pump_movement': '230'}
        physical = SimpleNamespace(pk=2, payload={'products': [row]})
        result = project_day({'AGO': history}, physical, None)
        self.assertEqual(result['AGO']['selected']['raw_pump_minus_stock']['value'], '40')
        self.assertEqual(result['AGO']['historical']['raw_pump_minus_stock']['value'], '20')
        self.assertEqual(project_period([result], 1)['raw_pump_minus_stock']['series'][0]['known_subtotal'], '40')
        row['tank_movement'] = '0'
        self.assertEqual(project_day({'AGO': history}, physical, None)['AGO']['selected']['raw_pump_minus_stock']['value'], '230')
        del row['pump_movement']
        self.assertIsNone(project_day({'AGO': history}, physical, None)['AGO']['selected']['raw_pump_minus_stock']['value'])

    def test_reviewed_chargeable_evidence_and_negative_deposit(self):
        from daily_ops.services.historical_import import product_result

        site = Station.objects.create(name='Calculation test')
        def record(field, value):
            return {'field': field, 'value': str(value), 'type': 'n', 'formula': None, 'coordinate': 'H3'}

        rows = {key: record(key, val) for key, val in {'opening': 3000, 'closing': 2400, 'pump sales': 635}.items()}
        rows['date'] = {'workbook': 'Synthetic', 'sheet': 'PMS', 'sha256': ''}
        reviewed = {key: {'value': str(val), 'evidence': 'Synthetic'} for key, val in {
            'opening litres': 3100, 'received litres': 0, 'returned litres': 8, 'non-sales pump litres': 4,
            'gross cash sales': 700000, 'cash paid expenses': 700001, 'observed bank deposits': 699500,
        }.items()}
        day = date(2026, 9, 1)
        result = product_result(site, day, 'pms', rows, 3000, False, reviewed)
        metrics = result['metrics']
        self.assertEqual(metrics['platform_chargeable_volume']['value'], '623')
        self.assertEqual(metrics['platform_stock_movement']['value'], '700')
        self.assertEqual(result['inputs']['opening']['value'], '3000')
        self.assertEqual(metrics['expected_remaining_cash']['value'], '-1')
        self.assertIsNone(metrics['expected_bank_deposit']['value'])
        self.assertIsNone(metrics['bank_discrepancy']['value'])
        reviewed['chargeable pump litres'] = {'value': '1000', 'evidence': 'Contradiction'}
        with self.assertRaisesRegex(ValueError, 'chargeable volume'):
            product_result(site, day, 'pms', rows, None, False, reviewed)

    def test_legacy_only_period_uses_submitted_available_station_result(self):
        from django.utils import timezone
        from rest_framework.test import APIClient
        from daily_ops.models import DailyEntry, DailyResult

        fixture = HistoricalFixture()
        fixture.setUp()
        entry = DailyEntry.objects.create(
            station=fixture.station, manager=fixture.owner, entry_date=fixture.day,
            status=DailyEntry.Status.SUBMITTED, submitted_at=timezone.now(),
            calculation_status=DailyEntry.CalculationStatus.AVAILABLE,
        )
        DailyResult.objects.create(daily_entry=entry, expected_revenue='999123', actual_sales='999000')
        client = APIClient()
        client.force_authenticate(fixture.owner)
        headers = {'HTTP_X_STATION_ID': str(fixture.station.pk)}
        dates = {'start': fixture.day, 'end': fixture.day}
        period = client.get('/api/station/reports/periods/', dates, **headers).json()['results'][0]
        metric = period['source_coverage']['legacy.station.expected_revenue']
        self.assertEqual(metric['series'][0]['known_subtotal'], '999123.00')
        self.assertEqual(metric['expected'], 1)
        self.assertEqual(period['source_coverage']['legacy.station.actual_sales']['series'], [{
            'source': 'legacy', 'basis': 'legacy_station_aggregate', 'known_subtotal': '999000.00', 'available': 1,
        }])
        self.assertIsNone(period['metrics']['financial.accounted_revenue']['total'])
        product = client.get('/api/station/reports/periods/', {**dates, 'product': 'PMS'}, **headers).json()['results'][0]
        self.assertNotIn('legacy.station.actual_sales', product.get('source_coverage', {}))
        oversight = client.get('/api/station/oversight/daily/', dates, **headers).json()['results'][0]
        self.assertIn('STATION', oversight['reconciliation_sources'])
        export = client.get('/api/station/exports/period-report/', {**dates, 'export_format': 'xlsx'}, **headers)
        self.assertEqual(export.status_code, 200)
        with ZipFile(BytesIO(export.content)) as file:
            xml = file.read('xl/worksheets/sheet1.xml')
            self.assertIn(b'999123.00', xml)
            self.assertIn(b'legacy_station_aggregate', xml)

    def test_legacy_actual_sales_contributes_only_on_dates_without_staged_accounted_revenue(self):
        from types import SimpleNamespace
        from daily_ops.api.historical_projection import LEGACY_METRICS, project_day, project_period

        legacy = SimpleNamespace(pk=1, **dict.fromkeys(LEGACY_METRICS, '999000'))
        staged = SimpleNamespace(pk=2, payload={'station': {'accounted_revenue': '0'}})
        workbook = SimpleNamespace(batch_id=3, result={'metrics': {
            'reported_pump_volume': {'value': '100', 'basis': 'recorded'},
        }})
        days = [
            project_day({}, None, staged, legacy=legacy),
            project_day({'PMS': workbook}, None, None, legacy=legacy),
        ]
        key = 'legacy.station.actual_sales'
        self.assertNotIn(key, days[0]['STATION']['selected'])
        self.assertIn(key, days[0]['STATION']['legacy_evidence'])
        coverage = project_period(days, 4, 2)
        self.assertEqual((coverage[key]['available'], coverage[key]['expected']), (1, 2))
        self.assertEqual(coverage[key]['series'][0]['known_subtotal'], '999000')
        self.assertEqual(coverage['reported_pump_volume']['series'][0]['known_subtotal'], '100')

    @skipUnless(connection.vendor == 'postgresql', 'Requires local PostgreSQL command target.')
    def test_invalid_apply_dates_are_durably_audited(self):
        from unittest.mock import patch
        from django.core.management import call_command, CommandError

        with self.settings(DEBUG=True), patch.dict('os.environ', {'HISTORICAL_LOCAL_DATABASE': connection.settings_dict['NAME']}), \
                patch.dict(connection.settings_dict, {'HOST': '/local-socket'}):
            for start, end in [('2026-09-02', '2026-09-01'), ('invalid', '2026-09-01'), ('2024-01-01', '2026-09-01')]:
                with self.assertRaisesMessage(CommandError, 'Select a valid date interval'):
                    call_command('import_historical', '--station', '1', '--organisation', '1', '--operator', '1',
                                 '--start', start, '--end', end, '--apply', 'a' * 64, 'test.xlsx')
        self.assertEqual(HistoricalAttemptEvent.objects.filter(outcome='rejected', failure_category='date_scope').count(), 3)
        self.assertFalse(HistoricalImport.objects.exists())

    def test_daily_period_and_export_select_official_gap_with_matching_components(self):
        from django.utils import timezone
        from rest_framework.test import APIClient
        from daily_ops.models import HistoricalProductVersion, PhysicalCalculation, StageRevision, TradingDay

        fixture = HistoricalFixture()
        fixture.setUp()
        sources = fixture.sources
        plan, _, _, _ = prepare(fixture.station, fixture.day, fixture.day, sources)
        batch, _ = apply(fixture.station, fixture.owner, fixture.day, fixture.day, sources, digest(plan), '')
        # Use a distinct day in this fixture for an immutable snapshot which already has a strict workbook gap.
        comparison_day = date(2026, 9, 2)
        historical = {'basis': 'reported_input_arithmetic', 'value': '20'}
        HistoricalProductVersion.objects.create(
            batch=batch, station=fixture.station, product='ago', date=comparison_day,
            result={'metrics': {'raw_pump_minus_stock': historical}},
        )
        day = TradingDay.objects.create(station=fixture.station, trading_date=comparison_day)
        client = APIClient()
        client.force_authenticate(fixture.owner)
        headers = {'HTTP_X_STATION_ID': str(fixture.station.pk)}
        dates = {'start': comparison_day, 'end': comparison_day, 'product': 'AGO'}
        period_url = '/api/station/reports/periods/'
        result = client.get(period_url, dates, **headers).json()['results'][0]
        self.assertEqual(result['daily_sources']['AGO']['selected']['raw_pump_minus_stock']['value'], '20')
        revision = StageRevision.objects.create(
            day=day, stage='operational', status='submitted', created_by=fixture.owner,
            submitted_by=fixture.owner, submitted_at=timezone.now(),
        )
        PhysicalCalculation.objects.create(
            station=fixture.station, trading_date=comparison_day, revision=revision, calculated_by=fixture.owner,
            status='available', payload={'products': [
                {'product': 'AGO', 'tank_movement': '190', 'pump_movement': '230'},
            ]},
        )
        result = client.get(period_url, dates, **headers).json()['results'][0]
        self.assertEqual(result['daily_sources']['AGO']['selected']['raw_pump_minus_stock']['value'], '40')
        self.assertEqual(result['daily_sources']['AGO']['historical']['raw_pump_minus_stock']['value'], '20')
        monthly = client.get(period_url, {**dates, 'group': 'monthly'}, **headers).json()['results'][0]
        self.assertEqual(monthly['source_coverage']['raw_pump_minus_stock']['series'][0]['known_subtotal'], '40')
        oversight = client.get('/api/station/oversight/daily/', dates, **headers).json()['results'][0]
        self.assertEqual(oversight['reconciliation_sources']['AGO']['selected']['raw_pump_minus_stock']['value'], '40')
        for kind in ('xlsx', 'pdf'):
            response = client.get('/api/station/exports/period-report/', {**dates, 'export_format': kind}, **headers)
            self.assertEqual(response.status_code, 200)
            if kind == 'xlsx':
                with ZipFile(BytesIO(response.content)) as file:
                    xml = file.read('xl/worksheets/sheet1.xml')
                self.assertIn(b'raw_pump_minus_stock', xml)
                self.assertIn(b'official_platform', xml)
            else:
                self.assertIn(b'raw_pump_minus_stock | ordinary | official_platform | 40', response.content)

    @skipUnless(connection.vendor == 'postgresql', 'Requires local PostgreSQL command target.')
    def test_apply_argument_rejections_preserve_only_available_context(self):
        from unittest.mock import patch
        from django.core.management import call_command, CommandError

        digest = 'a' * 64
        cases = [
            (['--station=7', '--operator', '9', '--start', '2026-09-01'], 7, 9, digest),
            (['--station', '7', '--operator=9', '--end=2026-09-01'], 7, 9, digest),
            (['--station=invalid', '--operator=9'], None, 9, digest),
            (['--station=7', '--operator=invalid'], 7, None, digest),
        ]
        with self.settings(DEBUG=True), patch.dict('os.environ', {'HISTORICAL_LOCAL_DATABASE': connection.settings_dict['NAME']}), \
                patch.dict(connection.settings_dict, {'HOST': '/local-socket'}):
            for args, _, _, _ in cases:
                with self.assertRaises(CommandError):
                    call_command('import_historical', '--organisation=1', f'--apply={digest}', *args, 'test.xlsx')
            with self.assertRaises(CommandError):
                call_command('import_historical', '--station=7', '--operator=9', 'test.xlsx', '--apply')
            with self.assertRaises(CommandError):
                call_command('import_historical', '--station=7', 'test.xlsx')
        events = HistoricalAttemptEvent.objects.order_by('pk')
        self.assertEqual(list(events.values_list('station_id', 'operator_id', 'plan_digest')),
                         [item[1:] for item in cases] + [(7, 9, '')])
        self.assertEqual(set(events.values_list('outcome', 'failure_category')), {('rejected', 'arguments')})
        self.assertFalse(HistoricalImport.objects.exists())

    def test_ordinary_gap_does_not_depend_on_history_or_period_boundary(self):
        from django.utils import timezone
        from rest_framework.test import APIClient
        from daily_ops.models import HistoricalProductVersion, PhysicalCalculation, StageRevision, TradingDay

        fixture = HistoricalFixture()
        fixture.setUp()
        day = date(2026, 12, 1)
        november = date(2026, 11, 30)
        trading = TradingDay.objects.create(station=fixture.station, trading_date=day)
        revision = StageRevision.objects.create(
            day=trading, stage='operational', status='submitted', created_by=fixture.owner,
            submitted_by=fixture.owner, submitted_at=timezone.now(),
        )
        PhysicalCalculation.objects.create(
            station=fixture.station, trading_date=day, revision=revision, calculated_by=fixture.owner,
            status='available', payload={'products': [
                {'product': 'AGO', 'tank_movement': '190', 'pump_movement': '230'},
            ]},
        )
        client = APIClient()
        client.force_authenticate(fixture.owner)
        headers = {'HTTP_X_STATION_ID': str(fixture.station.pk)}
        dates = {'start': day, 'end': day, 'product': 'AGO'}
        url = '/api/station/reports/periods/'
        name = 'raw_pump_minus_stock'

        daily = client.get(url, dates, **headers).json()['results'][0]
        self.assertEqual(daily['daily_sources']['AGO']['selected'][name]['value'], '40')
        oversight = client.get('/api/station/oversight/daily/', dates, **headers).json()['results'][0]
        self.assertEqual(oversight['reconciliation_sources']['AGO']['selected'][name]['value'], '40')
        for kind in ('xlsx', 'pdf'):
            response = client.get('/api/station/exports/period-report/', {**dates, 'export_format': kind}, **headers)
            self.assertEqual(response.status_code, 200)
            if kind == 'xlsx':
                with ZipFile(BytesIO(response.content)) as file:
                    xml = file.read('xl/worksheets/sheet1.xml')
                self.assertIn(b'raw_pump_minus_stock', xml)
                self.assertIn(b'>40<', xml)
            else:
                self.assertIn(b'raw_pump_minus_stock | ordinary | official_platform | 40', response.content)
        agnostic = client.get(url, {**dates, 'product': ''}, **headers).json()['results'][0]
        self.assertEqual(agnostic['source_coverage'][name]['expected'], 2)
        filtered = client.get(url, {**dates, 'product': 'PMS'}, **headers).json()['results'][0]
        self.assertNotIn(name, filtered.get('source_coverage', {}))

        baseline = client.get(url, {**dates, 'group': 'monthly'}, **headers).json()['results'][0]
        self.assertFalse(HistoricalImport.objects.exists())
        batch = HistoricalImport.objects.create(
            station=fixture.station, operator=fixture.owner, start=november, end=november,
            digest='b' * 64, plan={'reason': 'Synthetic historical boundary'},
        )
        HistoricalProductVersion.objects.create(
            batch=batch, station=fixture.station, product='ago', date=november,
            result={'metrics': {name: {'basis': 'reported_input_arithmetic', 'value': '20'}}},
        )
        historical, mixed = client.get(url, {**dates, 'start': november, 'group': 'monthly'}, **headers).json()['results']
        self.assertEqual(historical['source_coverage'][name]['series'][0]['known_subtotal'], '20')
        self.assertEqual(mixed, baseline)
        self.assertEqual(client.get(url, {**dates, 'group': 'monthly'}, **headers).json()['results'][0], baseline)
