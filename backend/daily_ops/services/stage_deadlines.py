"""Deadline helpers for station submissions in Africa/Lagos trading time."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

LAGOS = ZoneInfo('Africa/Lagos')


def submission_deadline(trading_date):
    return datetime.combine(trading_date + timedelta(days=1), time(12), tzinfo=LAGOS)


def is_late(trading_date, submitted_at):
    if submitted_at.tzinfo is None or submitted_at.utcoffset() is None:
        raise ValueError('An aware submission timestamp is required.')
    return submitted_at > submission_deadline(trading_date)
