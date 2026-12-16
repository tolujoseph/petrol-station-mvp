"""Station-scoped investigation of workbook sources and historical results."""
import csv
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from textwrap import wrap

from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import DailyEntry, HistoricalAttemptEvent, HistoricalImport, HistoricalProductVersion, HistoricalSourceCell, StageRevision
from .foundation import query_date, station_for
from .permissions import IsOwner
from .report_export import pdf, xlsx


PHYSICAL_COMPARISONS = (
    ('raw', 'raw_stock_movement', 'raw_pump_minus_stock'),
    ('raw_scenario', 'stock_movement_blank_delivery_scenario', 'raw_pump_minus_stock_scenario'),
    ('calibrated', 'expected_volume_if_no_non_sales_consumption', None),
)


BANK_SHEETS = ('bank transaction', 'banked transaction ')
TRANSFER_SHEET = 'phine prosperity '


def workbook_amount(cell):
    if cell and cell.source.get('type') == 'n' and cell.source.get('value') is not None:
        return Decimal(cell.source['value'])
    return None


def workbook_comparison(kind, expected, recorded, basis):
    expected_amount = workbook_amount(expected)
    recorded_amount = workbook_amount(recorded)
    return {
        'kind': kind, 'expected': str(expected_amount) if expected_amount is not None else None,
        'recorded': str(recorded_amount) if recorded_amount is not None else None,
        'difference': str(recorded_amount - expected_amount)
        if expected_amount is not None and recorded_amount is not None else None,
        'basis': basis, 'difference_order': basis, 'unit': 'NGN', 'tolerance': None,
        'status': 'confirmed' if expected_amount is not None and recorded_amount is not None else 'missing',
        'sources': [
            {'workbook': cell.workbook.name, 'sheet': cell.sheet, 'cell': cell.coordinate}
            for cell in (expected, recorded) if cell is not None
        ],
    }


def comparisons(result, cells):
    metrics = result['metrics']
    pump = metrics['reported_pump_volume']['value']
    rows = []
    for key, expected_key, gap_key in PHYSICAL_COMPARISONS:
        expected = metrics[expected_key]['value']
        difference = metrics[gap_key]['value'] if gap_key else (
            str(Decimal(pump) - Decimal(expected)) if pump is not None and expected is not None else None
        )
        rows.append({
            'kind': key, 'expected': expected, 'recorded': pump, 'difference': difference,
            'basis': metrics[expected_key]['basis'],
            'difference_order': 'Reported pump volume minus calibrated expected volume' if key == 'calibrated'
            else 'Reported pump volume minus stock movement', 'unit': 'L', 'tolerance': None,
            'status': 'missing' if difference is None else 'recorded' if key == 'raw' else 'conditional',
        })

    money = metrics['reported_price_pump_revenue']
    rows.append({
        'kind': 'manager_gross_sales', 'expected': money['value'], 'recorded': money['manager_value'],
        'difference': money['difference'], 'basis': money['basis'], 'difference_order': 'Pump volume × workbook price minus manager gross sales', 'unit': 'NGN', 'tolerance': None,
        'status': 'missing' if money['difference'] is None else 'confirmed',
    })
    for finding in result['findings']:
        if 'prior_closing' in finding:
            rows.append({
                'kind': 'stock_continuity', 'expected': finding['prior_closing'], 'recorded': finding['opening'],
                'difference': str(Decimal(finding['opening']) - Decimal(finding['prior_closing'])),
                'basis': 'Recorded stock readings', 'difference_order': 'Recorded opening minus prior closing', 'unit': 'L', 'tolerance': None,
                'status': 'confirmed',
            })
    product_sheet = result['source']['sheet']
    for sheets, kind, field, basis in (
        (BANK_SHEETS, 'workbook_bank', 'total bank', 'Companion bank column minus manager cash residual'),
        ((TRANSFER_SHEET,), 'workbook_transfer', 'transfer', 'Companion transfer column minus manager transfer'),
    ):
        companion = [cells[(sheet, 'product')] for sheet in sheets if (sheet, 'product') in cells]
        if len(companion) == 1:
            rows.append(workbook_comparison(kind, cells.get((product_sheet, field)), companion[0], basis))
    return rows


def directional(values):
    return {
        'shortage': str(sum((-value for value in values if value < 0), Decimal(0))) if values else None,
        'excess': str(sum((value for value in values if value > 0), Decimal(0))) if values else None,
        'available': len(values),
        'differences': sum(value != 0 for value in values),
    }


class HistoricalReportView(APIView):
    permission_classes = [IsOwner]

    def get(self, request):
        station = station_for(request.user, write=True, request=request)
        query = request.query_params
        if query.get('imports') == 'true':
            return Response({'imports': list(HistoricalImport.objects.filter(station=station)
                                             .order_by('-id').values('id', 'start', 'end', 'created_at')[:100])})
        if query.get('attempts') == 'true':
            events = HistoricalAttemptEvent.objects.filter(station_id=station.pk).order_by('-pk')[:250]
            return Response({'events': list(events.values(
                'attempt', 'operator_id', 'created_at', 'source_digest', 'plan_digest',
                'outcome', 'failure_category', 'batch_id',
            ))})
        batch = query.get('batch')
        if batch is not None:
            if not batch.isdigit():
                raise serializers.ValidationError({'batch': 'Expected a numeric batch ID.'})
            batch = get_object_or_404(HistoricalImport, station=station, pk=batch)
            cells = HistoricalSourceCell.objects.filter(workbook__batch=batch).select_related('workbook')
            if query.get('date'):
                cells = cells.filter(business_date=query_date(query['date']))
            if query.get('sheet'):
                cells = cells.filter(sheet=query['sheet'])
            for field, lookup in (('workbook', 'workbook__name'), ('cell', 'coordinate'), ('product', 'product')):
                if query.get(field):
                    cells = cells.filter(**{lookup: query[field]})
            try:
                page = int(query.get('page', '1'))
            except ValueError:
                page = 0
            if page < 1:
                raise serializers.ValidationError({'page': 'Specify a positive page.'})
            count = cells.count()
            return Response({
                'count': count, 'page': page, 'page_size': 250,
                'batch': batch.pk, 'created_at': batch.created_at, 'operator': batch.operator_id,
                'digest': batch.digest, 'plan': batch.plan,
                'cells': [{**row.source, 'workbook': row.workbook.name, 'sha256': row.workbook.sha256,
                           'sheet': row.sheet, 'business_date': row.business_date, 'product': row.product}
                          for row in cells.order_by('workbook_id', 'pk')[(page-1)*250:page*250]],
            })

        start = query_date(query.get('start'))
        end = query_date(query.get('end'))
        grouping = query.get('grouping', 'custom')
        product = query.get('product', '').lower()
        if start > end or (end - start).days > 366 or product not in ('', 'ago', 'pms'):
            raise serializers.ValidationError('Choose a valid range up to 367 days and product.')
        if grouping not in ('daily', 'weekly', 'monthly', 'yearly', 'custom'):
            raise serializers.ValidationError({'grouping': 'Unknown reporting interval.'})
        versions = HistoricalProductVersion.objects.filter(station=station, date__range=(start, end))
        if query.get('history') != 'true':
            versions = versions.filter(successor__isnull=True)
        if product:
            versions = versions.filter(product=product)
        ordinary = set(StageRevision.objects.filter(
            day__station=station, day__trading_date__range=(start, end),
        ).values_list('day__trading_date', flat=True))
        ordinary.update(DailyEntry.objects.filter(
            station=station, entry_date__range=(start, end),
        ).values_list('entry_date', flat=True))

        def period(day):
            if grouping == 'daily':
                return day.isoformat()
            if grouping == 'weekly':
                return (day - timedelta(days=day.weekday())).isoformat()
            if grouping == 'monthly':
                return day.strftime('%Y-%m')
            if grouping == 'yearly':
                return str(day.year)
            return f'{start}/{end}'

        versions = list(versions.select_related('batch').order_by('date', 'product', 'pk'))
        workbook_cells = defaultdict(dict)
        cells = HistoricalSourceCell.objects.filter(
            workbook__batch_id__in={version.batch_id for version in versions}, business_date__range=(start, end),
            product__in=('pms', 'ago'),
        ).filter(
            Q(sheet__in=(*BANK_SHEETS, TRANSFER_SHEET)) | Q(source__field__in=('total bank', 'transfer')),
        ).select_related('workbook')
        for cell in cells:
            key = (cell.workbook.batch_id, cell.workbook.name, cell.business_date, cell.product)
            field = 'product' if cell.sheet in (*BANK_SHEETS, TRANSFER_SHEET) else cell.source['field']
            workbook_cells[key][(cell.sheet, field)] = cell

        results = []
        groups = defaultdict(lambda: defaultdict(list))
        denominators = defaultdict(int)
        comparisons_by_period = defaultdict(lambda: defaultdict(list))
        for offset in range((end - start).days + 1):
            day = start + timedelta(days=offset)
            denominators[period(day)] += 1 if product else 2
        for version in versions:
            current = query.get('history') != 'true' or not hasattr(version, 'successor')
            overlap = version.date in ordinary
            key = (version.batch_id, version.result['source']['workbook'], version.date, version.product)
            investigation = comparisons(version.result, workbook_cells.get(key, {}))
            results.append({
                'comparisons': investigation,
                **version.result, 'ordinary_overlap': overlap, 'date': version.date.isoformat(),
                'product': version.product, 'batch': version.batch_id, 'current': current,
                'id': version.pk, 'predecessor': version.predecessor_id, 'reason': version.batch.plan['reason'],
            })
            if not current:
                continue
            for row in investigation:
                values = comparisons_by_period[period(version.date)][row['kind']]
                if row['difference'] is not None:
                    values.append(Decimal(row['difference']))
            for name, metric in version.result['metrics'].items():
                values = groups[period(version.date)][name]
                if metric['value'] is not None:
                    values.append(Decimal(metric['value']))
        metric_names = {name for metrics in groups.values() for name in metrics}
        for key in denominators:
            for name in metric_names:
                groups[key].setdefault(name, [])
        periods = [{
            'period': key, 'calendar_product_days': denominators[key],
            'comparisons': {kind: directional(values) for kind, values in comparisons_by_period[key].items()},
            'coverage': {name: {
                'known_subtotal': str(sum(values)) if values else None,
                'available': len(values), 'expected': denominators[key],
                'complete': len(values) == denominators[key],
            } for name, values in metrics.items()},
        } for key, metrics in sorted(groups.items())]
        bundle = {'source': 'historical', 'start': str(start), 'end': str(end), 'results': results,
                  'periods': periods, 'difference_convention': 'Comparison rows specify their operand order. Manager metric differences are independent minus manager.'}
        file_format = query.get('export_format')
        if not file_format:
            if query.get('summary') == 'true':
                return Response({key: value for key, value in bundle.items() if key != 'results'})
            return Response(bundle)
        rows = [['Date or period', 'Product', 'Metric', 'Basis', 'Comparison baseline or value', 'Recorded or manager value',
                 'Signed difference', 'Source batch or coverage', 'Source cell', 'Notes']]
        for entry in results:
            for row in entry['comparisons']:
                rows.append([entry['date'], entry['product'], row['kind'], row['basis'],
                             row['expected'] or 'Unavailable', row['recorded'] or 'Unavailable',
                             row['difference'] or 'Unavailable', entry['batch'],
                             ' | '.join(f"{source['sheet']}!{source['cell']}" for source in row.get('sources', [])),
                             f"{row['difference_order']} | {row['status']} | {row['unit']} | Tolerance unavailable"])
            assumptions = entry.get('scenario_assumptions', {})
            for name, metric in entry['metrics'].items():
                notes = ', '.join(metric['missing'])
                if metric['difference'] is not None:
                    notes = 'Independent calculation minus manager value'
                if metric['basis'] == 'conditional_workbook_prices_and_owner_rules':
                    notes = ' | '.join(filter(None, [notes, 'Reported workbook prices; calibration 4.25%',
                        'Blank delivery assumed zero for stock scenario' if assumptions.get('blank_delivery_as_zero') else '',
                        assumptions.get('non_sales_consumption'), assumptions.get('pump_chargeability')]))
                if entry['ordinary_overlap']:
                    notes = ' | '.join(filter(None, [notes, 'Ordinary overlap']))
                rows.append([entry['date'], entry['product'], name, metric['basis'], metric['value'] or 'Unavailable',
                             metric.get('manager_value') or '', metric['difference'] or '', entry['batch'],
                             metric['manager_cell'] or '',
                             notes])
            for name, manager in entry.get('manager_metrics', {}).items():
                rows.append([entry['date'], entry['product'], name, 'Original manager', '', manager['value'] or '',
                             '', entry['batch'], manager['cell'], ''])
            for name, value in entry['inputs'].items():
                rows.append([entry['date'], entry['product'], name,
                             {'derived_aggregate': 'Verified formula-derived input', 'unavailable': 'Unavailable input'}
                             .get(value.get('status'), 'Recorded input'), value['value'] or 'Unavailable',
                             '', '', entry['batch'], value['cell'] or '', ' + '.join(value.get('terms', []))])
        for entry in periods:
            for kind, totals in entry['comparisons'].items():
                if kind in {key for key, _, _ in PHYSICAL_COMPARISONS}:
                    for direction in ('shortage', 'excess'):
                        rows.append([entry['period'], product, f'{kind} {direction}', 'Directional subtotal',
                                     totals[direction] or 'Unavailable', '', '',
                                     f"{totals['available']}/{entry['calendar_product_days']}", '', 'L'])
            for name, coverage in entry['coverage'].items():
                rows.append([entry['period'], product, name, 'Known subtotal', coverage['known_subtotal'] or 'Unavailable',
                             '', '', f"{coverage['available']}/{coverage['expected']}", '', ''])
        if file_format == 'json':
            return Response(bundle, headers={'Content-Disposition': 'attachment; filename="historical.json"'})
        if file_format == 'xlsx':
            data, mime = xlsx(rows), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        elif file_format == 'pdf':
            lines = [line for row in rows for line in wrap(' | '.join(map(str, row)), width=110)]
            data, mime = pdf(lines), 'application/pdf'
        elif file_format == 'csv':
            buffer = StringIO()
            def csv_value(value):
                if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
                    try:
                        Decimal(value)
                    except ArithmeticError:
                        return "'" + value
                return value

            csv.writer(buffer).writerows([csv_value(value) for value in row] for row in rows)
            data, mime = buffer.getvalue(), 'text/csv'
        else:
            raise serializers.ValidationError({'export_format': 'Use CSV, JSON, XLSX or PDF.'})
        return HttpResponse(data, content_type=mime,
                            headers={'Content-Disposition': f'attachment; filename="historical.{file_format}"'})
