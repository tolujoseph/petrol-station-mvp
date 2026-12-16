
from decimal import Decimal
from types import SimpleNamespace

from daily_ops.models import (
    FinancialTransaction,
    FuelDelivery,
    ProductSettings,
    ProductPrice,
    PumpReading,
    ReconciliationSettings,
    TankReading,
    VerifiedOpening,
)
from .querysets import official_daily_entry_ids

class MissingOpeningError(ValueError):
    """No reliable opening exists for the legacy aggregate calculation."""


def calculate_pump_volume(reading: PumpReading) -> Decimal:
    official_ids = official_daily_entry_ids(reading.daily_entry.station)
    previous_reading = (
        PumpReading.objects.filter(
            pump=reading.pump,
            daily_entry_id__in=official_ids,
            daily_entry__entry_date__lt=reading.daily_entry.entry_date,
        )
        .order_by(
            "-daily_entry__entry_date",
            "-daily_entry__submitted_at",
            "-daily_entry_id",
        )
        .first()
    )

    if previous_reading is None:
        raise MissingOpeningError(f'No previous official pump reading exists for {reading.pump.label}; nozzle openings cannot be inferred as a pump reading.')

    movement = reading.closing_reading - previous_reading.closing_reading
    if movement < 0:
        raise ValueError(f'Negative pump movement for {reading.pump.label}; review readings.')
    return movement


def calculate_tank_movement(reading: TankReading) -> Decimal:
    official_ids = official_daily_entry_ids(reading.daily_entry.station)
    previous_reading = (
        TankReading.objects.filter(
            tank=reading.tank,
            daily_entry_id__in=official_ids,
            daily_entry__entry_date__lt=reading.daily_entry.entry_date,
        )
        .order_by(
            "-daily_entry__entry_date",
            "-daily_entry__submitted_at",
            "-daily_entry_id",
        )
        .first()
    )

    if previous_reading is None:
        verified = VerifiedOpening.objects.filter(tank=reading.tank, trading_date=reading.daily_entry.entry_date).order_by('-verified_at', '-id').first()
        if verified is None:
            raise MissingOpeningError(f'No verified tank opening exists for {reading.tank.label} on this trading date.')
        opening_stock = verified.reading
    else:
        opening_stock = previous_reading.closing_reading

    deliveries = FuelDelivery.objects.filter(
        tank=reading.tank,
        delivery_date=reading.daily_entry.entry_date,
    )

    total_deliveries = sum(
        (delivery.quantity for delivery in deliveries),
        Decimal("0.00"),
    )

    movement = opening_stock + total_deliveries - reading.closing_reading
    if movement < 0:
        raise ValueError(f'Negative tank movement for {reading.tank.label}; review readings and deliveries.')
    return movement


def reconcile_physical_volume(
    pump_volume: Decimal,
    tank_movement: Decimal,
    tolerance: Decimal,
) -> dict:
    difference = abs(pump_volume - tank_movement)

    return {
        "pump_volume": pump_volume,
        "tank_movement": tank_movement,
        "difference": difference,
        "within_tolerance": difference <= tolerance,
    }


def calibration_volume(sales_volume: Decimal, calibration_rate: Decimal) -> Decimal:
    return sales_volume * calibration_rate


def calculate_expected_sales_volume(
    tank_movement: Decimal,
    adjustment_divisor: Decimal,
    adjustment_factor: Decimal,
) -> Decimal:
    if adjustment_divisor == 0:
        raise ValueError("Adjustment divisor cannot be zero.")

    adjustment = (
        tank_movement / adjustment_divisor
    ) * adjustment_factor

    return tank_movement + adjustment


def calculate_expected_revenue(
    expected_sales_volume: Decimal,
    selling_price: Decimal,
) -> Decimal:
    return expected_sales_volume * selling_price


def get_product_settings(
    station,
    product_type,
    entry_date,
) -> ProductSettings | None:
    selling = resolve_price(station, product_type, ProductPrice.Kind.SELLING, entry_date)
    landing = resolve_price(station, product_type, ProductPrice.Kind.LANDING, entry_date)
    if selling['amount'] is None or landing['amount'] is None:
        return None
    return SimpleNamespace(selling_price=selling['amount'], landing_cost=landing['amount'], selling_price_id=selling['price_id'], landing_cost_id=landing['price_id'])


def resolve_price(station, product_type, kind, entry_date):
    """Resolve each price independently, including preserved legacy records."""
    price = ProductPrice.objects.filter(station=station, product_type=product_type, kind=kind, effective_from__lte=entry_date, is_current=True).order_by('-effective_from').first()
    legacy = ProductSettings.objects.filter(station=station, product_type=product_type, effective_from__lte=entry_date).order_by('-effective_from').first()
    if price and (not legacy or price.effective_from >= legacy.effective_from):
        return {'amount': price.amount, 'price_id': price.id, 'invalid_legacy': False}
    if legacy:
        value = legacy.selling_price if kind == ProductPrice.Kind.SELLING else legacy.landing_cost
        return {'amount': value if value >= 0 else None, 'price_id': None, 'invalid_legacy': value < 0}
    return {'amount': None, 'price_id': None, 'invalid_legacy': False}


def get_reconciliation_settings(
    station,
    entry_date,
) -> ReconciliationSettings | None:
    return (
        ReconciliationSettings.objects.filter(
            station=station,
            effective_from__lte=entry_date,
        )
        .order_by("-effective_from")
        .first()
    )


def calculate_actual_sales(transactions) -> Decimal:
    sales_transaction_types = {
        FinancialTransaction.TransactionType.POS,
        FinancialTransaction.TransactionType.CASH_BANK,
        FinancialTransaction.TransactionType.CREDIT,
    }

    return sum(
        (
            item.amount
            for item in transactions
            if item.transaction_type in sales_transaction_types
        ),
        Decimal("0.00"),
    )


def reconcile_financial_sales(
    expected_revenue: Decimal,
    actual_sales: Decimal,
) -> dict:
    difference = expected_revenue - actual_sales

    return {
        "expected_revenue": expected_revenue,
        "actual_sales": actual_sales,
        "difference": difference,
    }


def calculate_fuel_cost(
    tank_movement: Decimal,
    landing_cost: Decimal,
) -> Decimal:
    return tank_movement * landing_cost


def calculate_gross_profit(
    expected_revenue: Decimal,
    fuel_cost: Decimal,
) -> Decimal:
    return expected_revenue - fuel_cost


def calculate_net_profit(
    gross_profit: Decimal,
    expenses: Decimal,
) -> Decimal:
    return gross_profit - expenses


def chargeable_pump_volume(raw, returned, through):
    """Apply physically attributed deductions to raw metered volume."""
    if returned + through > raw:
        raise ValueError('Returned and pump-consumed fuel exceeds pump movement.')
    return raw - returned - through
