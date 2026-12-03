# Milestone 4 — financial reconciliation

Financial results are explicit station/date snapshots tied to official stage
revisions and a physical calculation, with per-product price and settings
provenance. Source corrections and relevant price, settings and physical changes
invalidate affected results without deleting history. Recalculation is explicit;
retry returns the current snapshot. Facts and evidence are stored independently.

Expected and pump revenue use the corresponding physical volumes. Sales fuel
cost uses sales-related depletion; non-sales consumption is an expense once.
Accounted sales include cash, POS, sales transfers and credit sales only.
Cash reconciliation uses independently recorded remaining cash and cash-paid
expenses. Unattributed operating expenses are included once at station level;
product net is before shared expenses. Unattributed sales cannot be assigned to
products. `other` remains unresolved: discount and refund accounting are not
invented. Product and station totals become partial when dependencies are absent.

Financial entry field changes create immutable versions. Facts hold the specific
version and classification. Hidden fields cannot be newly selected; historic
facts and versions remain visible. No automated banking matching, settlement or
credit balance calculation is introduced. Product allocation of shared expenses
and treatment of discounts/refunds require owner decisions.

Migration 0036 adds financial result and field history tables and a nullable
fact reference; existing facts remain unchanged. PostgreSQL concurrency and
production storage crash atomicity remain Milestone 8 work.

## Acceptance remediation

Applicable products are derived from dated equipment and submitted readings,
including unmapped nozzles. Incomplete physical coverage makes dependent station
totals unavailable while labelled known product subtotals remain accessible.
Expected and pump discrepancies each expose separate shortage, excess and net
amounts plus a product-aware anomaly indicator. Invalid legacy price provenance
retains the original value and source without using the price.

Configured facts preserve their version and classification in drafts. Standard
unconfigured classifications remain usable with partial field configuration.
Correction drafts carry all prior facts and explicit source links; inherited
evidence stays attached to its immutable source. Owner-authorised reasoned corrections may switch a carried
fact to the current active version of the same field. Historical facts,
submitted evidence and previous results remain intact. Migration 0037
invalidates current financial snapshots produced before these checks; historical
payloads remain available. Existing snapshots can be recalculated explicitly.
Migration 0038 adds optional explicit fact lineage without backfilling historical
records. Older unfinished correction drafts restore previous facts separately
before submission; direct linking of existing draft facts is disabled. Migration
0040 adds an audit trail for idempotent restorations. Migration 0041 marks
pre-existing ambiguous facts and older manual links for review, detaches unsafe
draft links while retaining their audit records, and invalidates affected current
financial results. Untrusted links never inherit evidence; ambiguous totals
remain partial instead of silently counting a possible duplicate. Restoring a source is independent of
other facts sharing its classification and never moves unrelated evidence.

Migration 0042 identifies potentially ambiguous unlinked historical submitted
corrections, including legacy replacements, propagates uncertainty and
invalidates affected current calculations without changing saved payloads.
Expense, sales and cash dependencies are evaluated independently. Owners can
inspect facts and evidence and record reasoned, idempotent `independent`,
`duplicate` or `superseded` decisions. A new official financial correction
preserves source facts and evidence, records the decision and excludes duplicate
or superseded facts from subsequent calculations. Later corrections inherit the
decision. Review acknowledgement does not resolve ambiguity; recalculation
failure does not undo a saved owner resolution.

Financial submissions and ambiguity resolutions share lineage, classification
and evidence validation. Excluded facts do not meet ordinary mandatory-input
requirements. A resolution that exposes missing actual cash leaves dependent
cash discrepancy unavailable while retaining independently known metrics.
Every successful calculation, including a normal endpoint retry, attaches the
first matching result to its exact resolution audit without overwriting history.
New resolutions retain a frozen impact with their original operational and
physical references. An owner may recover that exact impact as a non-current
historical result even after later submissions; repeated recovery is idempotent.
Migration 0043 adds the retained snapshot and recovery state without inventing
inputs for older resolutions. Missing or incomplete historical dependencies are
reported explicitly. Migration 0044 removes unsupported certification of attached
legacy results without deleting them. Certification requires matching retained
snapshot payload, revision and source references; a revision match alone is not
enough. General historical recalculation remains Milestone 6.
Migration 0045 applies the same versioned provenance validation used by recovery,
attachment and serialization to existing associations. Matching null references
do not certify a complete result; a legitimately missing dependency must be
explicitly represented in a partial snapshot.

Submitted financial corrections that change accounted sales or its product
attribution are recorded as owner-review flags, with the original and corrected
facts, actor, time, reason and revenue impact. Unknown impact is flagged rather
than fabricated. Acknowledgement is recorded but never gates the submission;
pending flags remain visible after later corrections. Migration 0039 backfills
identifiable prior corrections while preserving facts and prior calculations.
First replacements of legacy financial submissions are flagged with unknown
historical impact rather than equating cash banked with gross cash sales.
The control does not infer intent from amounts or prove misconduct. Notification
delivery remains deferred to Milestone 6.
