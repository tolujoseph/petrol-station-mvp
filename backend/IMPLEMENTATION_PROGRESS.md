# Remaining backend implementation progress

Baseline: branch `feature/owner-requirements-upgrade`, commit `a373ce2`; Milestones 1–4 accepted per assignment. Existing accepted code is retained. Work is not yet ready for acceptance.

Dependency order and checklist:

1. [ ] Banking transaction facts, allocation, audited corrections, reconciliation and calendar (Milestone 5).
2. [ ] Historical recalculation obligations, alerts/outbox, closure enforcement (Milestone 6).
3. [ ] Owner reporting, exports and tested integration contract (Milestone 7).
4. [ ] Production database, evidence, security, observability, recovery and deployment preparation (Milestone 8).
5. [ ] Full regression, migration, integration and environment-specific verification; release risk register.

Open decisions: shared expenses, discounts/refunds, banking charges, working calendar, notification policy, closure policy and correction review remain subject to owner confirmation. PostgreSQL concurrency and real production storage must not be claimed tested without those services.

## Current checkpoint

In progress: deposit facts, station-scoped idempotency, immutable correction
versions, per-date allocations, over-allocation validation, duplicate bank
reference protection, and a read-only reconciliation endpoint using the accepted
financial result. Added migrations 0046–0047 and targeted tests. This is not
complete Milestone 5: configurable historical calendar, evidence, verification,
versioned reconciliations and broader combined-failure coverage remain open.
Milestones 6–8 and the frontend integration deliverables have not been built.
The reconciliation endpoint currently uses a provisional Monday–Friday
calendar and must not be described as a final production banking workflow.

Banking duplicate detection currently protects only nonblank references for the
same bank-account string; distinct/blank references cannot establish transaction
identity. Resolve this before presenting duplicate prevention as complete. The
reconciliation response is computed on demand and is not a historical snapshot.
No PostgreSQL instance or production storage has been verified at this checkpoint.

Checkpoint verification: 252 tests run, 251 passed and one PostgreSQL-only test
skipped on SQLite. Django system checks, migration consistency and tracked and
untracked diff whitespace checks passed. The test database was created from
migrations. This does not verify production concurrency or storage.

Resumed checkpoint: added effective-dated, owner-configured working calendars
and owner reconciliation verification tied to exact financial calculation,
allocation IDs and calendar version. Verification becomes non-current when
inputs change, without erasing its audit record. The provisional weekday default
remains for dates without configuration. Banking evidence and versioned banking
calculations remain outstanding; subsequent milestones remain open.

Additional implemented subset: owner-only, date-bounded raw stage-facts export
(JSON pagination or streaming CSV), independent of financial calculation success.
It includes unreviewed official stage submissions but not legacy combined entries.
This is not the complete Milestone 7 reporting and export suite.

Bank reconciliation now supports immutable, idempotent input-versioned snapshots
and history; current GET remains live and distinguishes a changed input set
from an existing snapshot. This is not a substitute for the remaining banking
evidence and lifecycle testing. Added public liveness and database readiness
probes; readiness does not yet cover evidence storage or background workers.

Latest verification: 256 tests run, 255 passed and one PostgreSQL-specific test
skipped; Django checks, migration consistency, fresh test-database migrations
and tracked/untracked diff checks passed. Migrations now extend through 0049.

Still required: banking supporting evidence and recovery, complete obligation
and discrepancy listings and combined-failure coverage; dependency-aware
historical recalculation; alerts and notification outbox; month closure; full
owner dashboards and exports; frontend integration deliverables; PostgreSQL and
production storage/security verification; observability beyond basic probes;
backup/restore, deployment and release-readiness documentation. None of these
are certified complete by this checkpoint.

Latest work: owner daily oversight with explicit missing days, current-result
checks and no invented product allocation; bounded owner recalculation retries
in chronological physical-then-financial order with isolated per-day failures.
Targeted tests pass. Recalculation does not yet reconstruct stale inherited
openings or persist general recalculation obligations; alerting, month closure,
full reporting, banking evidence and production requirements remain outstanding.
Exact next task: implement persistent dependency-aware recalculation obligations
and safe stale-opening provenance handling without mutating submitted facts,
then continue the remaining M5–M8 checklist.

Migration 0050 adds persisted per-stage status and attempt counts for explicit
range retries, exposed by GET /api/station/recalculate/. This is an initial
retry ledger, not a complete dependency obligation engine: invalidation does
not yet create these rows and ordinary calculation endpoints do not update them.
Exact next task: connect every invalidation and individual calculation path to a
single concurrency-safe obligation service, and implement non-mutating stale
opening derivation with explicit provenance. Then implement banking evidence,
month closure, alerts/outbox, complete reporting and the production checklist.

Integration checkpoint after migration 0050: 258 tests run, 257 passed and one
PostgreSQL-specific test skipped. Django system and migration consistency checks,
fresh test database migrations and tracked/untracked diff checks passed. No real
PostgreSQL instance was running; neither psycopg driver is installed in the
project environment. Current backend is not ready for independent acceptance.

M5 continuation: migration 0051 adds immutable deposit evidence and restoration
events. Upload/retry/download/recovery reuse stage evidence integrity checks;
matching recovery copies never replace the original object. Correction details
identify ancestor evidence and its source. Reconciliation verification checks
attached evidence and incorporates evidence IDs into its input fingerprint.
Added paginated banking obligation listing, same-day calendar stale-write checks,
and current-source checks for financial results. Targeted evidence and banking
tests are in progress. Exact next task: complete M5 combined failure tests,
including evidence recovery and correction, calendar retry and reconciliation
history; address any failures before beginning M6.

M5 functional checkpoint: deposit evidence, recovery, inherited provenance,
calendar retry protection, current-source validation, obligation listing and
reasoned void corrections are implemented. Targeted banking/evidence tests:
12 passed. Remaining external and acceptance risks are documented in
MILESTONE_5.md, including duplicate transaction identification without reliable
references and storage/database crash atomicity. Exact next task: M6 persistent
calculation obligations: connect every invalidation and individual calculation
path to a shared concurrency-safe service, then implement non-mutating stale
opening derivation with dated provenance; continue with closure and alerts.

M5 integration checkpoint: 265 tests run, 264 passed and one PostgreSQL-specific
test skipped. Django system checks, migration consistency, fresh test-database
migrations and tracked/untracked diff checks passed. Migrations extend to 0052.
External storage/database crash atomicity and real PostgreSQL concurrency remain
unverified. M6 is next; no generalized dependency engine is claimed complete.

Resumed M6 implementation: automatic physical/financial invalidation now creates
station-locked obligations; ordinary and range calculations update the same
ledger, and failed attempts are recorded outside the failed calculation
transaction. Migration 0053 backfills identifiable missing/mismatched results.
The physical calculator derives invalidated inherited openings from current
eligible predecessor facts in memory, retaining their IDs in the new result and
leaving submitted facts and old results untouched. Missing dates or unreviewed
predecessors remain unavailable. Targeted tests cover corrected and unreviewed
predecessors, retries, failures, backfill and pre-existing migration paths.
This is not yet a completed historical dependency engine.

Expanded M8 scope from the latest assignment: multi-organisation tenancy and
central access control; session revocation and access lifecycle; security audit
and protected logging; monitoring, rate limiting, SOC 2 readiness documentation,
and a multi-organisation security test dataset. These remain unimplemented.
Exact next task: run the full regression and migration suite for the M6 ledger
and opening changes, repair any failures, then complete dependency edge cases
and implement audited closure enforcement before proceeding to alerting.

M6 integration checkpoint after obligation and opening changes: 269 tests run,
268 passed and one PostgreSQL-specific test skipped. Django system checks,
migration consistency, fresh test database migrations and tracked/untracked diff
checks passed. Existing historical migration tests that exercise current APIs now
migrate through 0053 before doing so; historical data transitions remain tested.

Still open: review dependency propagation and stale-opening edge cases; automatic
recalculation beyond explicit ranges; enforce audited month closure across every
mutation path; persistent alerts, owner review and notification outbox; all M7,
expanded M8 tenancy/access/security-audit requirements and required integration,
security and operational documents. Exact next task: implement the M6 closure
policy and centralized guard, enumerate every API/admin/service mutation path,
then test close/reopen and attempted bypasses before implementing alerts.

Additional M6 work: migration 0054–0055 adds reasoned, idempotent owner month
closure/reopening events with an inspection snapshot and an explicit
acknowledgement requirement for incomplete periods. Station-locked guards now
cover official stage submission and ambiguity resolution, historical equipment,
openings, dated prices/settings/attestations, banking deposits and evidence,
calendars and the shared revision invalidation service. Backdated changes that
would affect a later closed month are blocked. Existing draft and submission
retries remain available. Targeted closure, stage and migration tests pass; a
271-test full run passed before the final draft-replay adjustment, which was
then covered by 40 targeted tests. M6 is not complete: inspect all service and
administrative bypasses, improve historical dependency coverage, and implement
persistent alerts, review and notification outbox/delivery.

Exact next task: finish M6 by testing remaining closure paths (including legacy
settings, attestations, evidence and admin), then implement a station-scoped,
deduplicated persistent alert evaluator and audited review, with durable email
outbox, recipient configuration, retries and isolated failures. Continue M7,
expanded M8 and all requested documentation afterward.

M6 continuation: migrations 0056–0057 add station-scoped detected conditions,
audit reviews, recipient change history and deduplicated email outbox entries.
Evaluation is available through an owner endpoint and scheduled station/date
command; post-commit attempts follow calculation and banking changes without
rolling back facts on failure. Delivery has a station-scoped retry command and
records generic failure state. Alert conditions retain uncertainty rather than
silently clearing when source calculations are incomplete. Owner acknowledgement
is distinct from resolution; an active detected condition cannot be resolved.
Targeted alert/closure tests pass. Limitations: scheduler and mail transport need
production configuration; process crashes can duplicate accepted email; review
is currently owner-only because no supervisor role exists. Exact next task:
run full regression and migration checks for M6, review closure/invalidation and
alert edge cases, then begin M7 dashboards, aggregation and exports. Expanded
M8 tenancy, security auditing, access lifecycle and SOC 2 readiness remain open.

M7 continuation: added source-checked period aggregation (daily, ISO weekly,
monthly, yearly and custom) with per-metric known subtotals, complete totals only
when all dates are known, separate shortages/excesses and product net-before-
shared labels. Sales-method metrics exclude repayments and unresolved ambiguous
values. Added XLSX/PDF period, inventory and alert exports, plus historical
business-audit JSON/CSV exports, with station-owner scope and explicit limits.
Targeted tests pass; a generated PDF was accepted by local `pdfinfo`; external
Excel reader compatibility remains unverified. Current reporting is scoped to a
single assigned station; cross-organisation reporting awaits M8 tenancy work.
Exact next task: complete M7 regression tests for period boundaries, opposing
product discrepancies, missing/ambiguous facts, shared expenses and exports;
then implement expanded M8 central access control, organisation migration,
security audit, lifecycle and production readiness without inferring ownership.

## Recovery and release checkpoint

This section supersedes the older checkpoints above. The branch was checked at
`a373ce2`. Milestones 5–7 were present, alongside migrations 0058–0062 and
initial security, access administration and PostgreSQL workflow tests. The
old PostgreSQL cluster could not be restarted and was left intact. A new
socket-only cluster was initialised under a private temporary directory.

Recovered suites passed with 305 tests on PostgreSQL and 300 passed with
five PostgreSQL-specific skips on SQLite. The first updated PostgreSQL
checkpoint passed all 308 tests. Later changes added trusted-proxy TLS and
sentinel tests, account/session hardening, production storage, SMTP, package
patches and additional station lock rechecks. The latest consolidated
verification is recorded below. The demo workflow and a separate local
PostgreSQL database/evidence restoration succeeded.

Frontend integration, Milestones 5–8, security, deployment, recovery and release
documents are in this directory. Production environment verification and policy
decisions remain in RELEASE_READINESS.md.

Consolidated regression with the patched lockfile collected 311 tests on both
engines: 305 passed and six PostgreSQL-only cases skipped on SQLite, and all
311 passed on PostgreSQL. Both runs built fresh test databases and exercised
historical migrations. Django system and migration consistency checks passed.
The production settings check passed with the optional HSTS flags enabled,
static collection succeeded, and Gunicorn loaded its configuration. The Docker
daemon was unavailable. The isolated PostgreSQL restore, dependency re-scan
and frontend demo smoke passed. Final targeted runs covered the subsequent stage evidence storage-key change,
tighter platform security audit scope and bank verification observation version.
The PostgreSQL evidence/security/concurrency run passed 38 tests, and the final
PostgreSQL bank/security/concurrency run passed 31. Focused SQLite runs passed
28 evidence/security tests, 14 privileged access tests and 12 banking tests.
The archive command produced valid JSON Lines and a completion audit event.

## Targeted independent acceptance remediation

Implemented all five reported changes. Closed-period direct calculations,
automatic publication paths and bank snapshot/verification writes use the same
station-locked guard. Range results identify blocked dates and keep existing
obligations intact. The permission check now runs at the writing transaction
for direct and range calculations, failed-attempt recording and alert refresh.
An explicit system entry point handles operator and post-commit alert work.
Handover checks the recipient's current primary or secondary grant, and identity
reports server-derived platform capabilities. Shared business-date boundaries
apply to trading, banking, reporting, month closures and retries.

The provisional closure policy and shared PostgreSQL runtime identity risk
are documented in the milestone and security files. External rollout checks
and outstanding business decisions remain in RELEASE_READINESS.md.

Final targeted acceptance verification passed on both engines. PostgreSQL 17
passed all 320 tests, including 11 PostgreSQL-only cases. SQLite passed 309
tests and skipped those 11 cases. Both suites covered fresh migrations and
historical migration regressions. Django system checks, migration consistency,
OpenAPI YAML checks, and tracked and untracked whitespace checks passed.

## Final access administration concurrency remediation

The independent reviewer accepted Milestones 1–7 and all five original runtime
fixes. The final password-reset/revocation race was reproduced on PostgreSQL
before the fix. Revocation locked the organisation and station before waiting
for the subject account. The password transaction held that account while its
deferred security audit foreign key needed a key-share lock on the organisation.
The original PostgreSQL trace showed revocation waiting at the account lock
and password reset waiting at commit. The session-version increment and audit
remain transactional.

Account and organisation updates now use explicit no-key write locks. Grant
offboarding limits related-row locks to the assignment table, preserving the
organisation → station → account → grant order. The new deterministic tests
cover password-first and revocation-first, including stored password and grant
changes, both version increments, invalidated sessions and both audit events.
The targeted PostgreSQL run passed all 17 tests before the full regression runs.
OpenAPI now documents platform and station-scoped header rules.

Final regression passed on PostgreSQL 17 with 322 tests, including 13
PostgreSQL-only cases. SQLite passed 309 tests with 13 PostgreSQL-only skips.
Django system checks, migration consistency, OpenAPI YAML parsing and tracked
and untracked whitespace checks passed. No new deadlock appeared in the
isolated PostgreSQL server log after the pre-fix reproduction.

## Historical workbook imports

Added an append-only station-scoped workbook and product-version store, local
read-only planning and transactional apply command, reviewed interpretation
inputs, authorization, historical exports, and an additive oversight field.
The owner workspace has a read-only historical route with period grouping,
coverage, issue filters, and workbook/version provenance.

Use `manage.py import_historical --help` for command arguments. The default
operation is dry-run. Apply requires the reviewed digest, explicit owner,
organisation, station and date range, and a debug PostgreSQL database reached
over an explicitly selected Unix socket. Use `--reason` to supersede earlier
historical interpretations. Optional `--decisions` accepts a JSON array of
objects with date, lowercase product, field, decimal value and evidence.
Use explicit zero decisions only when the evidence establishes zero. Review
decisions are retained in the new immutable batch. The allowed field list is
in `daily_ops/services/historical_review.py`. Use only independently confirmed,
deduplicated amounts, and only bank deposits allocated to the reviewed date.
An incomplete decision set keeps dependent metrics unavailable.

Actual workbook bytes, isolated databases, review settings and report output
are kept outside both repositories. No historical workflow writes ordinary
entries, readings, stage status, banking verification, alerts or outbox items.

### Independent acceptance remediation

Mapping version 2 validates bounded addition of nonnegative literals for
closing stock, pump sales and labelled expense cells and checks the reproduced
sum against the original cache. Source coordinates, original formula and terms
remain available through the owner workbook view. The blank-delivery scenario
is calculated separately using reported prices and the 4.25% owner rule. It
does not certify the absence of non-sales movements or independently verify a
receipt. JOF and Shell, expenses and POS product fields have manager-reported
known subtotals; companion POS matches carry both source pointers and are
excluded from those subtotals.

Owner reports and oversight now carry a per-product metric projection for
current reviewed ordinary calculations and historical evidence. Metrics with
different bases retain separate subtotals. Shared ordinary station costs and
bank allocations remain in the ordinary station section. Historical workbook
source lookups accept exact coordinates and paginate bulk provenance.

Apply attempts record start and sanitized terminal events. The successful
terminal event shares the publication transaction; rollback leaves the start
event and permits a failed or rejected event to be recorded independently.
Exact retries record a separate attempt pair. A process killed before an
outcome leaves a visible start event. After confirming termination an owner
can run `abandon_historical_attempt --operator ID --station ID --confirm-terminated UUID`
on the same local review target and rerun the import plan. Workbook binaries
are accessible to authorized database operators for verification and backup;
web owners can read station-scoped source cells, without a raw-byte endpoint.
The review database should use a non-owner application role with SELECT and
INSERT only for historical tables on any future deployed system.

### Targeted final acceptance fixes

Mapping version 3 labels strict pump gaps as reported-input arithmetic and
retains earlier immutable versions. Optional evidenced `opening litres` is a
versioned decision. The reviewed calculation recomputes downstream metrics
using its effective inputs and checks prior closing continuity without imputing
an opening. Reviewed chargeable volumes must agree with documented raw volume
and deductions. A negative expected cash amount stays visible while deposit
expectation and bank variance require review. Invalid date scopes are recorded
as rejected apply attempts after the local-target check.
