"""Capture changes in accounted revenue as an owner-review audit, never approval."""
from decimal import Decimal
from collections import defaultdict
from ..models import FinancialCorrectionReview
from .financial_facts import effective_facts

SALES = {'gross_cash_sales', 'pos_sales', 'sales_transfer', 'credit_sales'}
KNOWN = SALES | {'actual_remaining_cash', 'expense', 'internal_transfer', 'deposit', 'repayment', 'imprest', 'owner_drawing'}


def fact_snapshot(fact):
    return {'id': fact.pk, 'source_fact': fact.source_fact_id, 'lineage_ambiguous': fact.lineage_ambiguous, 'source_link_untrusted': fact.source_link_untrusted, 'financial_effect':fact.financial_effect, 'classification': fact.classification,
            'field_version': fact.field_version_id, 'amount': str(fact.amount), 'product_type': fact.product_type, 'product_unknown': fact.product_unknown,
            'fact_date': fact.fact_date.isoformat() if fact.fact_date else None, 'description': fact.description,
            'reference': fact.reference, 'recipient': fact.recipient, 'payment_method': fact.payment_method}


def summarize(revision):
    facts = list(revision.financial_facts.select_related('field_version').order_by('id'))
    active = effective_facts(facts)
    known = 'gross_cash_sales' in {f.classification for f in active} and all((not f.lineage_ambiguous or f.classification not in SALES) and f.classification in KNOWN and (not f.field_version_id or
        (f.field_version.station_id == revision.day.station_id and f.field_version.classification == f.classification)) for f in active)
    products = defaultdict(Decimal)
    for fact in active:
        if fact.classification in SALES:
            products[fact.product_type or 'unallocated'] += fact.amount
    products = {key: value for key, value in products.items() if value}
    return sum(products.values(), Decimal('0')), known, [fact_snapshot(f) for f in facts], products


def capture_review(revision):
    if revision.stage != 'financial' or not (revision.previous_revision_id or revision.legacy_entry_id):
        return None
    previous = revision.previous_revision
    if previous:
        original, old_known, old_facts, old_products = summarize(previous)
    else:
        # Legacy cash-banked records are not gross cash sales. Preserve facts,
        # but do not infer a comparable historical revenue total.
        old_facts = [{'id': f.id, 'legacy_transaction_type': f.transaction_type, 'amount': str(f.amount),
                      'product_type': f.product_type, 'description': f.description}
                     for f in revision.legacy_entry.financial_transactions.order_by('id')]
        original, old_known, old_products = None, False, {}
    corrected, new_known, new_facts, new_products = summarize(revision)
    known = old_known and new_known
    has_ambiguity = revision.financial_facts.filter(lineage_ambiguous=True, financial_effect='included').exists() or bool(
        previous and previous.financial_facts.filter(lineage_ambiguous=True, financial_effect='included').exists())
    if known and original == corrected and old_products == new_products and not has_ambiguity:
        return None
    products = sorted(set(old_products) | set(new_products))
    return FinancialCorrectionReview.objects.create(revision=revision, previous_revision=previous, legacy_entry=revision.legacy_entry if not previous else None,
        actor=revision.submitted_by, submitted_at=revision.submitted_at, reason=revision.correction_reason,
        impact_known=known, original_sales=original if old_known else None, corrected_sales=corrected if new_known else None,
        sales_change=corrected-original if known else None,
        original_sales_by_product={key: str(old_products.get(key, Decimal('0'))) for key in products} if known else None,
        corrected_sales_by_product={key: str(new_products.get(key, Decimal('0'))) for key in products} if known else None,
        sales_change_by_product={key: str(new_products.get(key, Decimal('0'))-old_products.get(key, Decimal('0'))) for key in products} if known else None,
        original_facts=old_facts, corrected_facts=new_facts)


def review_detail(row):
    from .stages import official_revisions
    def amount(value): return str(value) if value is not None else None
    ambiguous = row.revision.financial_facts.filter(lineage_ambiguous=True).exists() or bool(
        row.previous_revision_id and row.previous_revision.financial_facts.filter(lineage_ambiguous=True).exists())
    affected = list(row.revision.financial_facts.filter(lineage_ambiguous=True, financial_effect='included'))
    if row.previous_revision_id:
        affected += list(row.previous_revision.financial_facts.filter(lineage_ambiguous=True, financial_effect='included'))
    sales_ambiguous = any(f.classification in SALES or (f.classification == 'other' and f.amount) for f in affected)
    known = row.impact_known and not sales_ambiguous
    current = official_revisions(row.revision.day.station).filter(stage='financial',day=row.revision.day).first()
    unresolved_current = bool(current and current.financial_facts.filter(lineage_ambiguous=True, financial_effect='included').exists())
    return {'id':row.id, 'revision':row.revision_id, 'previous_revision':row.previous_revision_id,
            'legacy_entry':row.legacy_entry_id,
            'trading_date':row.revision.day.trading_date, 'actor':row.actor_id, 'submitted_at':row.submitted_at,
            'reason':row.reason, 'impact_known':known, 'lineage_ambiguous':ambiguous,
            'lineage_resolution_required':unresolved_current,
            'original_sales':amount(row.original_sales) if not sales_ambiguous else None,
            'corrected_sales':amount(row.corrected_sales) if not sales_ambiguous else None,
            'sales_change':amount(row.sales_change) if known else None,
            'original_sales_by_product':row.original_sales_by_product if known else None,
            'corrected_sales_by_product':row.corrected_sales_by_product if known else None,
            'sales_change_by_product':row.sales_change_by_product if known else None,
            'recorded_impact_before_lineage_review':({'impact_known':row.impact_known, 'original_sales':amount(row.original_sales),
                'corrected_sales':amount(row.corrected_sales), 'sales_change':amount(row.sales_change)} if sales_ambiguous else None),
            'original_facts':row.original_facts, 'corrected_facts':row.corrected_facts,
            'review_required':row.reviewed_at is None, 'reviewed_by':row.reviewed_by_id,
            'reviewed_at':row.reviewed_at, 'review_note':row.review_note}
