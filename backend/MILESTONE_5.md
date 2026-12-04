# Milestone 5 — banking reconciliation

Deposits and allocations are independent recorded facts. Deposits have actual
bank dates; allocations have trading dates, optional product attribution and
positive amounts. The station lock and validation prevent allocating more than
the recorded deposit. An idempotency key protects retries and a nonblank bank
account/reference pair is unique among current records. An empty or incorrect
reference cannot identify a duplicate transaction; matching amounts do not prove
identity. Manual review remains necessary for those cases.

A reasoned correction creates a replacement version and preserves its source,
allocations and evidence. An explicit void is a correction with `voided: true`,
the original amount, no allocations and a reason; a later correction can replace
the void. Original versions remain accessible. Evidence is optional, private and
station-scoped. Its hash and original object are preserved; authorized recovery
writes and verifies a new matching copy. Corrected deposits show evidence IDs
and their original deposit association. Storage failures cannot silently report
success. Object storage and database commits are not atomic across process
crashes; the evidence inventory command identifies candidates for operator review.

The reconciliation uses the current, source-matched financial result's expected
cash deposit, which is gross cash minus cash-paid expenses. POS and credit
repayments are not bank deposits. Allocations are summed once per current
deposit. Missing, stale or negative expected amounts leave discrepancy and
outstanding unavailable. Excess and shortage are separate. A configurable
effective-dated station working-week calendar supports explicit excluded dates;
Monday–Friday is provisional when no calendar applies, with no invented public
holidays. Owner verification records the exact calculation, allocations, calendar
and evidence reviewed; changed inputs invalidate its current display and missing
or corrupt evidence prevents verification. The write must include the observation
version displayed to the reviewer, so changing inputs require a new review. Reconciliation result snapshots retain
their input fingerprint and history. Current status is computed live; historical
snapshot status is as of its calculation time.

Bank charges, automatic POS settlement matching and full credit management are
outside this release. The banking workflow remains subject to consolidated
independent acceptance and production storage checks. PostgreSQL workflow tests exercise duplicate deposit and allocation serialization.

The acceptance closure guard blocks bank snapshot and verification writes for
closed periods. Live and historical reads remain available. Live expected
figures use persisted current financial results and never invoke a calculation.
