from django.db.models import OuterRef, Subquery

from ..models import FinancialFieldVersion


def applicable_fields(station, trading_date, *, as_of=None):
    """The version of each field for a trading date, optionally as configured at `as_of`."""
    versions = FinancialFieldVersion.objects.filter(station=station, effective_from__lte=trading_date)
    if as_of:
        versions = versions.filter(created_at__lte=as_of)
    latest = versions.filter(key=OuterRef('key')).order_by('-effective_from', '-id')
    return versions.filter(pk=Subquery(latest.values('pk')[:1]))


def publish_field_version(station, actor, *, previous, effective_from, name, classification, active, reason):
    """Publish under the station lock after authorization and date validation."""
    identity = {}
    if previous:
        previous.current = False
        previous.save(update_fields=['current'])
        identity['key'] = previous.key
    return FinancialFieldVersion.objects.create(
        station=station, created_by=actor, supersedes=previous, effective_from=effective_from,
        name=name, classification=classification, active=active, reason=reason, **identity,
    )
