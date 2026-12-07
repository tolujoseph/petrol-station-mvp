"""Shared lock-aware station accounting-period mutation guard."""
from django.db import connection
from rest_framework.exceptions import APIException
from ..models import AccountingMonthEvent, Station


class ClosedAccountingMonth(APIException):
    status_code = 409
    default_detail = 'An affected accounting month is closed; an owner must reopen it before changes.'
    default_code = 'closed_accounting_month'


def closed_months(station, from_month=None):
    rows = AccountingMonthEvent.objects.filter(station=station)
    if from_month is not None: rows = rows.filter(month__gte=from_month)
    states = {}
    for month, action in rows.order_by('month', '-id').values_list('month', 'action'):
        if month not in states: states[month] = action
    return {month for month, action in states.items() if action == 'close'}


def require_open(station, day, *, onward=False):
    """Call inside the transaction that performs the mutation, holding its station lock."""
    if not connection.in_atomic_block:
        raise RuntimeError('Month closure guard requires an atomic transaction.')
    Station.objects.select_for_update(no_key=True).get(pk=station.pk)
    month = day.replace(day=1)
    closed = closed_months(station, month)
    if (closed if onward else month in closed):
        raise ClosedAccountingMonth()
