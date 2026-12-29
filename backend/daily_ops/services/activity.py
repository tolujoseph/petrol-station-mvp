"""What people did at a station, in plain words, read from the records themselves."""
from datetime import datetime, time, timedelta

from ..models import (AlertReview, BankDeposit, DraftHandover, FinancialFieldVersion, ProductPrice, SecurityEvent,
                      StageEvidence, StageRevision, User, VerifiedOpening)
from django.db.models import Count, Q
from .stage_deadlines import LAGOS

KINDS = ('record', 'price', 'money', 'setup', 'people', 'signin')
RECORDS = {'operational': 'pump and tank readings', 'financial': 'money records'}
FUELS = {'PMS': 'petrol (PMS)', 'AGO': 'diesel (AGO)'}
naira = lambda amount: f'₦{amount:,.2f}'.removesuffix('.00')


def station_people(station):
    """Everyone who has or had an account at the station."""
    if station.organization_id is None:
        return User.objects.filter(station=station)
    return User.objects.filter(station_assignments__station=station).distinct()


def activity(station, start, end, *, person=None, kind=None):
    """Newest first. Nothing is stored for this list, so it cannot disagree with the records."""
    since, until = (datetime.combine(day, time.min, LAGOS) for day in (start, end + timedelta(days=1)))
    events = []

    def add(when, who, what, text, day=None, detail=''):
        if when and since <= when < until:
            events.append({'at': when, 'user_id': who, 'kind': what, 'text': text, 'trading_date': day, 'detail': detail})

    def within(field):
        return {f'{field}__gte': since, f'{field}__lt': until}

    if kind in (None, 'record'):
        records = StageRevision.objects.filter(day__station=station).select_related('day')
        photos = dict(StageEvidence.objects.filter(revision__in=records).values_list('revision').annotate(count=Count('id')))
        for row in records.filter(Q(**within('created_at')) | Q(**within('submitted_at')) | Q(**within('published_at'))):
            name, day = RECORDS[row.stage], row.day.trading_date
            count = photos.get(row.id, 0)
            if row.status == 'draft':
                add(row.created_at, row.created_by_id, 'record', f'Started the {name}, not sent yet', day)
            elif row.status == 'proposed':
                add(row.submitted_at, row.submitted_by_id, 'record', f'Sent a correction to the {name} for you to approve', day, row.correction_reason)
            else:
                add(row.submitted_at, row.submitted_by_id, 'record', f'Corrected the {name}' if row.previous_revision_id else f'Sent the {name}', day,
                    row.correction_reason or (f'{count} photo{"" if count == 1 else "s"}' if count else ''))
            if row.published_at:
                add(row.published_at, row.published_by_id, 'record', f'Approved a correction to the {name}', day)
        for row in DraftHandover.objects.filter(revision__day__station=station, **within('recorded_at')).select_related('revision__day', 'to_user'):
            add(row.recorded_at, row.actor_id, 'record', f'Passed the unfinished {RECORDS[row.revision.stage]} to {row.to_user.username}', row.revision.day.trading_date)
    if kind in (None, 'price'):
        for row in ProductPrice.objects.filter(station=station, **within('created_at')):
            before = ProductPrice.objects.filter(station=station, product_type=row.product_type, kind=row.kind, effective_from__lte=row.effective_from, id__lt=row.id).order_by('-effective_from', '-id').first()
            what = 'selling price' if row.kind == 'selling' else 'cost price'
            change = f'from {naira(before.amount)} to {naira(row.amount)}' if before and before.amount != row.amount else f'at {naira(row.amount)}'
            add(row.created_at, row.created_by_id, 'price', f'Set the {FUELS.get(row.product_type, row.product_type)} {what} {change}', row.effective_from, row.reason)
    if kind in (None, 'money'):
        for row in BankDeposit.objects.filter(station=station, **within('created_at')):
            text = 'Cancelled a bank deposit of' if row.voided else 'Corrected a bank deposit to' if row.supersedes_id or row.proposed_replacement_for_id else 'Wrote down a bank deposit of'
            add(row.created_at, row.created_by_id, 'money', f'{text} {naira(row.amount)}', row.deposit_date, row.reason)
        for row in AlertReview.objects.filter(alert__station=station, **within('recorded_at')).select_related('alert'):
            add(row.recorded_at, row.actor_id, 'money', 'Added a remark to a difference' if row.action == 'acknowledge' else 'Settled a difference', row.alert.trading_date, row.reason)
    if kind in (None, 'setup'):
        for row in FinancialFieldVersion.objects.filter(station=station, **within('created_at')):
            text = 'Stopped using' if not row.active else 'Changed' if row.supersedes_id else 'Added'
            add(row.created_at, row.created_by_id, 'setup', f'{text} the money line “{row.name}”', row.effective_from)
        openings = VerifiedOpening.objects.filter(Q(tank__station=station) | Q(nozzle__pump__station=station)).select_related('tank', 'nozzle__pump')
        for row in openings.filter(Q(**within('verified_at')) | Q(**within('withdrawn_at'))):
            name = row.tank.label if row.tank_id else f'{row.nozzle.pump.label}, {row.nozzle.label}'
            add(row.verified_at, row.verified_by_id, 'setup', f'{"Recorded a replaced meter on" if row.meter_replaced else "Set the opening reading of"} {name}: {row.reading:,.2f} L'.replace('.00 L', ' L'), row.trading_date, row.reason)
            add(row.withdrawn_at, row.withdrawn_by_id, 'setup', f'Took back the replaced meter on {name}', row.trading_date, row.withdrawal_reason)
        for row in SecurityEvent.objects.filter(station=station, action='station.started', **within('recorded_at')):
            add(row.recorded_at, row.actor_id, 'setup', 'Started daily records', row.metadata.get('start_date'))
    people = dict(station_people(station).values_list('id', 'username'))
    if kind in (None, 'signin'):
        for row in SecurityEvent.objects.filter(actor__in=list(people), station=station, action='authentication.login', **within('recorded_at')):
            add(row.recorded_at, row.actor_id, 'signin', 'Signed in')
    if kind in (None, 'people'):
        for row in SecurityEvent.objects.filter(station=station, action__startswith='member.', **within('recorded_at')):
            subject = people.get(row.metadata.get('subject_user_id'), 'an account')
            text = {'member.created': f'Added {subject}', 'member.password': f'Set a new password for {subject}',
                    'member.off': f'Switched off {subject}', 'member.on': f'Switched on {subject}'}.get(row.action)
            if text:
                add(row.recorded_at, row.actor_id, 'people', text)
    if person is not None:
        events = [event for event in events if event['user_id'] == person]
    events.sort(key=lambda event: event['at'], reverse=True)
    names = {row.id: row for row in User.objects.filter(pk__in={event['user_id'] for event in events})}
    for event in events:
        who = names.get(event['user_id'])
        event['person'], event['role'] = (who.username, who.role) if who else (None, None)
    return events
