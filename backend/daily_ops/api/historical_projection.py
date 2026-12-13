"""Product-day precedence shared by oversight, reports and exports."""
from collections import defaultdict
from decimal import Decimal

from ..models import DailyEntry, DailyResult, HistoricalProductVersion
from ..services.querysets import official_daily_entry_ids


OFFICIAL_METRICS = {
    'physical': {
        'raw_stock_movement': 'tank_movement',
        'reported_pump_volume': 'pump_movement',
        'platform_stock_movement': 'tank_movement',
        'platform_chargeable_volume': 'chargeable_pump_volume',
        'platform_expected_volume': 'expected_sales_volume',
    },
    'financial': {
        'platform_expected_revenue': 'expected_revenue',
        'platform_pump_revenue': 'pump_revenue',
        'platform_sales_fuel_cost': 'sales_fuel_cost',
        'platform_expected_gross_profit': 'expected_gross_profit',
        'platform_pump_gross_profit': 'pump_gross_profit',
        'platform_expected_net_profit': 'expected_net_before_shared',
        'platform_pump_net_profit': 'pump_net_before_shared',
        'accounted_revenue': 'accounted_revenue',
    },
}


REVIEWED_DEPENDENCIES = {
    'platform_chargeable_volume': ('reported_pump_volume',),
    'platform_expected_volume': ('platform_stock_movement',),
    'platform_sales_fuel_cost': ('platform_stock_movement',),
    'platform_expected_revenue': ('platform_expected_volume',),
    'platform_pump_revenue': ('platform_chargeable_volume', 'reported_pump_volume'),
    'platform_expected_gross_profit': ('platform_expected_revenue', 'platform_stock_movement', 'platform_sales_fuel_cost'),
    'platform_pump_gross_profit': ('platform_pump_revenue', 'reported_pump_volume', 'platform_sales_fuel_cost', 'platform_stock_movement'),
    'platform_expected_net_profit': ('platform_expected_gross_profit',),
    'platform_pump_net_profit': ('platform_pump_gross_profit',),
    'platform_expected_revenue_shortage': ('platform_expected_revenue', 'accounted_revenue'),
    'platform_pump_revenue_shortage': ('platform_pump_revenue', 'accounted_revenue'),
}


def historical_days(station, start, end):
    days = defaultdict(dict)
    for version in HistoricalProductVersion.objects.filter(
        station=station, date__range=(start, end), successor__isnull=True,
    ):
        days[version.date][version.product.upper()] = version
    return days


LEGACY_METRICS = {
    'tank_movement': ('physical', 'tank_movement'),
    'pump_volume': ('physical', 'pump_movement'),
    'physical_difference': ('physical', None),
    'expected_revenue': ('financial', 'expected_revenue'),
    'actual_sales': ('financial', 'accounted_revenue'),
    'financial_difference': ('financial', None),
    'fuel_cost': ('financial', 'sales_fuel_cost'),
    'gross_profit': ('financial', 'expected_gross_profit'),
    'expenses': ('financial', 'operating_expenses'),
    'net_profit': ('financial', 'expected_net_profit'),
}


def legacy_days(station, start, end):
    results = DailyResult.objects.filter(
        daily_entry_id__in=official_daily_entry_ids(station),
        daily_entry__entry_date__range=(start, end),
        daily_entry__calculation_status=DailyEntry.CalculationStatus.AVAILABLE,
    ).select_related('daily_entry')
    return {item.daily_entry.entry_date: item for item in results}


def legacy_projection(result, physical, financial):
    staged = {'physical': physical.payload.get('station_totals', {}) if physical else {},
              'financial': financial.payload.get('station', {}) if financial else {}}
    evidence = {
        'legacy.station.' + name: {'value': str(getattr(result, name)), 'source': 'legacy',
                                   'basis': 'legacy_station_aggregate', 'calculation': result.pk,
                                   'scope': 'station'}
        for name in LEGACY_METRICS
    }
    return {'historical': {}, 'legacy_evidence': evidence, 'batch': None, 'selected': {
        'legacy.station.' + name: evidence['legacy.station.' + name]
        for name, (kind, field) in LEGACY_METRICS.items() if not field or staged[kind].get(field) is None
    }}


def project_day(versions, physical, financial, product=None, legacy=None):
    projected = {}
    for code in ([product] if product else ('PMS', 'AGO')):
        version = versions.get(code)
        official = {}
        for kind, calculation in (('physical', physical), ('financial', financial)):
            if calculation:
                rows = calculation.payload.get('products', [])
                row = next((item for item in rows if item.get('product') == code), {})
                for name, field in OFFICIAL_METRICS[kind].items():
                    if row.get(field) is not None:
                        official[name] = {'value': str(row[field]), 'basis': 'official_platform',
                                          'source': 'ordinary', 'calculation': calculation.pk}
                if kind == 'physical':
                    stock, pump = row.get('tank_movement'), row.get('pump_movement')
                    if stock is not None and pump is not None:
                        gap = Decimal(str(pump)) - Decimal(str(stock))
                        official['raw_pump_minus_stock'] = {
                            'value': str(gap), 'basis': 'official_platform', 'source': 'ordinary',
                            'calculation': calculation.pk,
                        }
                    elif stock is not None or pump is not None:
                        official['raw_pump_minus_stock'] = {
                            'value': None, 'basis': 'official_platform', 'source': 'ordinary',
                            'calculation': calculation.pk, 'missing': ['both raw movements from the same calculation'],
                        }
        if not version and not official:
            continue
        historical = version.result['metrics'] if version else {}
        selected = {name: {**metric, 'source': 'historical', 'batch': version.batch_id}
                    for name, metric in historical.items()}
        # Keep scenario series as independent workbook comparisons. A reviewed
        # platform metric cannot be selected over a displaced dependency.
        ordinary_names = set(official)
        displaced = ordinary_names.copy()
        for name, dependencies in REVIEWED_DEPENDENCIES.items():
            if name in selected and name not in ordinary_names and displaced.intersection(dependencies):
                selected[name] = {**selected[name], 'value': None,
                                  'missing': ['compatible inputs from the same calculation']}
                displaced.add(name)
        selected.update(official)
        projected[code] = {'selected': selected, 'historical': historical,
                           'batch': version.batch_id if version else None,
                           'provenance': version.result.get('source') if version else None}
    if legacy and not product:
        projected['STATION'] = legacy_projection(legacy, physical, financial)
    return projected


def project_period(days, expected, station_days=None):
    values = defaultdict(lambda: defaultdict(list))
    for products in days:
        for projection in products.values():
            for name, metric in projection['selected'].items():
                if metric['value'] is not None:
                    values[name][(metric['source'], metric['basis'])].append(Decimal(metric['value']))
                else:
                    values[name]
    return {
        name: {
            'available': sum(map(len, series.values())), 'expected': denominator,
            'complete': len(series) == 1 and sum(map(len, series.values())) == denominator,
            'comparable': len(series) <= 1,
            'series': [{'source': source, 'basis': basis, 'known_subtotal': str(sum(items)),
                        'available': len(items)} for (source, basis), items in sorted(series.items())],
        }
        for name, series in values.items()
        for denominator in [station_days if station_days is not None and name.startswith("legacy.station.") else expected]
    }
