"""Selling-price changes made after a day's financial record was submitted.

The price in force at submission is rebuilt from append-only price rows, so a
later change stays visible however often the day is recalculated.
"""
from datetime import timedelta
from django.db.models.functions import Coalesce
from ..models import OperationalAlert, ProductPrice, ProductSettings, StageRevision


def first_financial_submission(station, day):
    return (StageRevision.objects.filter(day__station=station, day__trading_date=day, stage='financial', status='submitted')
            .order_by(Coalesce('published_at', 'submitted_at'), 'id').first())


def legacy_recorded_at(row):
    """Legacy settings have no timestamp of their own.

    The legacy endpoint saves matching selling and landing price rows in the
    same transaction; those give the time. Otherwise the row predates price
    history and is treated as already in force.
    """
    created = {}
    for kind, amount in (('selling', row.selling_price), ('landing', row.landing_cost)):
        first = (ProductPrice.objects.filter(station_id=row.station_id, product_type=row.product_type, kind=kind,
                                             effective_from=row.effective_from).order_by('id').first())
        if not first or first.amount != amount:
            return None
        created[kind] = first.created_at
    if abs(created['selling'] - created['landing']) > timedelta(seconds=5):
        return None
    return created['selling']


def in_force(prices, legacy, at):
    """One product's selling price as it stood at `at`; same precedence as calculations.resolve_price."""
    price = max((row for row in prices if row.created_at <= at),
                key=lambda row: (row.effective_from, row.id), default=None)
    setting = max((row for row, recorded in legacy if recorded is None or recorded <= at),
                  key=lambda row: row.effective_from, default=None)
    if price and (not setting or price.effective_from >= setting.effective_from):
        return price.amount
    return setting.selling_price if setting and setting.selling_price >= 0 else None


def person(user):
    return (user.get_full_name() or user.username) if user else None


def manager_price_changes(station, start, end):
    """Selling prices managers set or changed for a day before its financial submission.

    Later changes are left to `price_changes`. Saving the same amount changes nothing
    and is not listed.
    """
    rows = list(ProductPrice.objects.filter(station=station, kind='selling', effective_from__lte=end)
                .select_related('created_by').order_by('created_at', 'id'))
    found, submitted = {}, {}
    mine = [row for row in rows if row.effective_from >= start and row.created_by and row.created_by.role == 'manager']
    if not mine:
        return found
    for day, moment in (StageRevision.objects.filter(day__station=station, day__trading_date__range=(start, end), stage='financial', status='submitted')
                        .order_by(Coalesce('published_at', 'submitted_at'), 'id').values_list('day__trading_date', 'submitted_at')):
        submitted.setdefault(day, moment)
    settings = [(row, legacy_recorded_at(row)) for row in ProductSettings.objects.filter(station=station, effective_from__lte=end)]
    for row in mine:
        day, moment = row.effective_from, submitted.get(row.effective_from)
        if moment and row.created_at > moment:
            continue
        prices = [item for item in rows if item.product_type == row.product_type and item.effective_from <= day]
        legacy = [(item, at) for item, at in settings if item.product_type == row.product_type and item.effective_from <= day]
        earlier = [item for item in prices if (item.created_at, item.id) < (row.created_at, row.id)]
        old, new = in_force(earlier, legacy, row.created_at), in_force([*earlier, row], legacy, row.created_at)
        if old != new:
            found.setdefault(day, []).append({'product': row.product_type, 'old_price': old, 'new_price': new, 'changed_by': row.created_by_id,
                                              'changed_by_name': person(row.created_by), 'changed_at': row.created_at, 'submitted': bool(moment)})
    return found


def carried_price_cuts(station, start, end):
    """Per day, a manager's lower selling price still applying from an earlier date.

    It ends once an owner sets a price or reviews that change. The comparison is with the
    last price a manager did not set, so several small cuts count as one.
    """
    found, reviewed = {}, set()
    for alert in OperationalAlert.objects.filter(station=station, kind='price_change').exclude(review_status='unreviewed'):
        reviewed.add(alert.details.get('price_id'))
    by_product = {}
    for row in ProductPrice.objects.filter(station=station, kind='selling', effective_from__lte=end).select_related('created_by'):
        by_product.setdefault(row.product_type, []).append((row.effective_from, 1, row.id, row, row.amount))
    if not any(row.created_by and row.created_by.role == 'manager' for rows in by_product.values() for *_, row, _ in rows):
        return found
    for row in ProductSettings.objects.filter(station=station, effective_from__lte=end):
        if row.selling_price >= 0:
            by_product.setdefault(row.product_type, []).append((row.effective_from, 0, row.id, None, row.selling_price))
    for product, rows in by_product.items():
        rows.sort(key=lambda item: item[:3])
        for offset in range((end - start).days + 1):
            day, baseline, applied = start + timedelta(days=offset), None, None
            for effective, _, _, row, amount in rows:
                if effective > day: break
                managed = bool(row and row.created_by and row.created_by.role == 'manager')
                # The same price saved again changes nothing, so the cut keeps its first date.
                if not (managed and applied and amount == applied.amount): applied = row if managed else None
                if not managed: baseline = amount
                elif row.id in reviewed: baseline, applied = amount, None
            if applied and applied.effective_from < day and baseline is not None and applied.amount < baseline:
                found.setdefault(day, []).append({'product': product, 'old_price': baseline, 'new_price': applied.amount, 'since': applied.effective_from,
                                                  'changed_by': applied.created_by_id, 'changed_by_name': person(applied.created_by), 'changed_at': applied.created_at})
    return found


def price_changes(station, day):
    """One entry per product whose applicable selling price changed after submission."""
    submission = first_financial_submission(station, day)
    if not submission:
        return []
    moment = submission.submitted_at
    rows = list(ProductPrice.objects.filter(station=station, kind='selling', effective_from__lte=day)
                .select_related('created_by').order_by('created_at', 'id'))
    changed = []
    for product in sorted({row.product_type for row in rows if row.created_at > moment}):
        prices = [row for row in rows if row.product_type == product]
        legacy = [(row, legacy_recorded_at(row)) for row in
                  ProductSettings.objects.filter(station=station, product_type=product, effective_from__lte=day)]

        original = previous = in_force(prices, legacy, moment)
        events = []
        for row in prices:
            if row.created_at <= moment:
                continue
            amount = in_force(prices, legacy, row.created_at)
            if amount == previous:
                continue
            events.append({'price_id': row.id, 'old_price': previous, 'new_price': amount,
                           'changed_by': row.created_by_id,
                           'changed_by_name': person(row.created_by),
                           'changed_at': row.created_at.isoformat(), 'reason': row.reason})
            previous = amount
        if events:
            last = events[-1]
            changed.append({**last, 'product': product, 'old_price': original, 'changes': events})
    return changed
