"""Shared validation for every official financial revision."""
from rest_framework.exceptions import ValidationError
from ..models import StageEvidence, StageFinancialFact
from . import submission_answers
from .financial_facts import effective_facts


def validate_financial_submission(revision, station, *, require_mandatory=True, require_answers=True):
    # Imported lazily because the evidence API also uses this service.
    from ..api.stages import inherited_financial_evidence, verify_stored_evidence
    if revision.previous_revision_id and not revision.correction_reason.strip():
        raise ValidationError({'reason': 'A correction requires an explicit reason.'})
    facts = list(revision.financial_facts.select_related('field_version', 'source_fact'))
    for fact in facts:
        if fact.field_version_id and (fact.field_version.station_id != station.id or fact.classification != fact.field_version.classification):
            raise ValidationError({'financial_facts': 'A configured field classification or station does not match its recorded version.'})
        if fact.source_fact_id and fact.source_fact.revision_id != revision.previous_revision_id:
            raise ValidationError({'financial_facts': 'Fact lineage does not match the previous official revision.'})
        for evidence in StageEvidence.objects.filter(pk__in=inherited_financial_evidence(fact)):
            verify_stored_evidence(evidence)
    if revision.previous_revision_id:
        previous_ids = set(StageFinancialFact.objects.filter(revision_id=revision.previous_revision_id).values_list('id', flat=True))
        if previous_ids != {fact.source_fact_id for fact in facts if fact.source_fact_id}:
            raise ValidationError({'financial_facts': 'Restore every missing fact from the previous official revision before submitting this correction.'})
    if require_mandatory:
        types = {fact.classification for fact in effective_facts(facts)}
        for name in ('gross_cash_sales', 'actual_remaining_cash'):
            if name not in types:
                raise ValidationError({'financial_facts': f'At least one effective {name} is required.'})
        if require_answers:
            submission_answers.require_answers(revision)
    for evidence in revision.evidence.all():
        verify_stored_evidence(evidence)
