# Release readiness

The independent reviewer accepted Milestones 1–7 and re-verified the five
original runtime fixes. The final administration concurrency and OpenAPI
changes are ready for targeted review. Production release requires
the checks and decisions below.

## Targeted acceptance remediation

The five independent findings have implementation and regression coverage.
Closed-month publication returns 409 and leaves pending work recoverable.
Calculation, failure-ledger and manual alert writes recheck permissions under
the station lock. Draft handover accepts active secondary station grants and
rejects revoked, inactive, foreign and ineligible recipients. Identity exposes
explicit platform capabilities, and pathological boundary dates now produce
structured validation errors. The conservative closure policy remains
provisional pending owner confirmation.

The targeted acceptance rerun passed all 320 PostgreSQL tests and 309 SQLite
tests, with 11 PostgreSQL-only skips on SQLite. Both transaction orders passed
for closure and calculation publication, as did the access revocation,
failed-attempt and handover cases. Fresh and historical migrations, Django
system checks, migration consistency and whitespace checks passed.

## Final access administration remediation

A PostgreSQL deadlock could roll back revocation while a Django admin password
reset was committing its security event. Account and organisation write locks
now allow audit foreign-key checks, and membership offboarding locks only its
assignment rows at the grant step. Deterministic PostgreSQL tests verify both
orderings, both persisted changes, invalidated sessions, revoked access and
security events. OpenAPI documents station selection and the platform
header omission rules. Targeted PostgreSQL verification passed 17 tests.
Final PostgreSQL regression passed all 322 tests. SQLite passed 309 with
13 PostgreSQL-only skips. Django system, migration and whitespace checks passed.

## Earlier recovery and production verification

The consolidated run collected 311 tests on each engine. PostgreSQL passed all
311, and SQLite passed 305 with six PostgreSQL-only skips. The runs included
fresh and historical migration tests. Django system, migration consistency and
production settings checks passed. Static collection and Gunicorn configuration
loaded locally. See [IMPLEMENTATION_PROGRESS.md](IMPLEMENTATION_PROGRESS.md)
for the later focused security and evidence checks.

- Fixed access checks that could allow an in-flight stage write to continue
  after a competing station revocation and organisation-wide offboarding
  by an owner without access to all affected stations.
- Fixed session revival after deactivate/reactivate, untrusted forwarded
  protocol handling, and sensitive response delivery after audit failure.
- Bank verification now requires the exact observation version reviewed by
  the owner. A stale confirmation returns 409. Final targeted regressions
  covered this contract on both database engines.
- The locked dependency scan flagged Django REST Framework 3.18.1 and Pillow
  12.3.0. Updated to 3.18.3 and 13.0.0. The re-scan found no known advisories
  for the locked requirements.
- Local demo smoke exercised CSRF login, station selection, trading-day
  states, banking, report output and foreign-station denial. An isolated
  PostgreSQL dump/restore preserved submitted facts, allocations, login,
  audit and an authorised evidence download with matching digest.

## Business decisions

- Shared-expense allocation, discounts/refunds and bank charges.
- Approved working calendar and cutoff assumptions.
- Notification recipients, escalation and operational ownership.
- Final month closure and financial correction-review policies.

## Production verification blockers

- Container build and deployment smoke require a Docker daemon and the
  approved Cloud Run configuration. No Cloud Run project was contacted.
- Cloud SQL connectivity, encryption and runtime DB privileges, trusted
  ingress header behavior, private object permissions and cross-instance
  storage behavior require environment verification.
- Verify Secret Manager and IAM, protected audit archival and retention,
  SMTP and scheduled workers, notification retry, monitoring alerts,
  managed backup/PITR and rollback. The local restore verifies the logical
  backup path only.
- Security audit counts provide application throttling with concurrent
  request overshoot possible. Enforce hard distributed limits at ingress
  where required.
- Validate representative browser behavior and spreadsheet/PDF compatibility
  with the separate frontend and production origins.

## Deferred enhancements

- Machine-readable types beyond the bootstrap and trading-day schema,
  cross-station aggregate reporting and database row-level security.
- Provider-side email deduplication across process crashes, automated
  evidence orphan deletion, and advanced audit archive automation.
- Full credit accounts, POS settlement, automatic banking, intraday prices,
  tank transfers, expense approval and WhatsApp notifications are outside
  the release scope.
