"""Business-date validation shared by URL, query and request-body inputs."""
from datetime import date, timedelta

from django.utils.dateparse import parse_date
from rest_framework import serializers

MIN_BUSINESS_DATE = date(2, 1, 1)
MAX_BUSINESS_DATE = date(9998, 12, 31)
RANGE_ERROR = f'Use a business date from {MIN_BUSINESS_DATE} through {MAX_BUSINESS_DATE}.'


def validate_business_date(value):
    if not MIN_BUSINESS_DATE <= value <= MAX_BUSINESS_DATE:
        raise serializers.ValidationError(RANGE_ERROR)
    return value


def query_date(value, field='date'):
    try:
        parsed = parse_date(value)
    except (TypeError, ValueError, OverflowError):
        parsed = None
    if parsed is None:
        raise serializers.ValidationError({field: 'Use a valid YYYY-MM-DD date.'})
    try:
        return validate_business_date(parsed)
    except serializers.ValidationError:
        raise serializers.ValidationError({field: RANGE_ERROR}) from None


class BusinessDateField(serializers.DateField):
    def to_internal_value(self, value):
        return validate_business_date(super().to_internal_value(value))


def inclusive_dates(start, end):
    for offset in range((end - start).days + 1):
        yield start + timedelta(days=offset)
