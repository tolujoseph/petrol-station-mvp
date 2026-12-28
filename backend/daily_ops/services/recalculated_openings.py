"""Derive inherited openings from current submitted sources without editing facts."""
from copy import copy
from .stages import opening_values


def resolve_opening(reading):
    """The opening as it stands now, or none if an earlier source needs review first."""
    values = opening_values(reading, include_unreviewed=True)
    source = values['opening_source']
    unreviewed = bool(source and (source.revision.needs_equipment_review or source.revision.needs_legacy_review))
    if unreviewed:
        values = {**dict.fromkeys(values), 'opening_gap': False}
    derived = copy(reading)
    derived.opening, derived.opening_gap = values['opening'], values['opening_gap']
    for name in ('opening_source', 'legacy_tank_reading', 'verified_opening'):
        setattr(derived, name + '_id', values[name].id if values[name] else None)
    derived._opening_invalidated = unreviewed or values['opening'] is None
    return derived
