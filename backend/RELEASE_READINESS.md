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


## Financial field cutover after migration 0068

Before reopening manager entry, inventory each station's active undated financial fields
with an authorized station owner. Select the first trading date for prospective use of
the reviewed configuration. The date must be today or later in Africa/Lagos and must
pass the existing accounting-month guard.

From the backend directory, preview each affected station using its explicit station
and owner IDs. Use the same parameters with `--apply` after the owner confirms the list
and date. The command records the owner, reason, and effective date on each new version.

```sh
python manage.py cutover_financial_fields --station STATION_ID --owner OWNER_ID \
  --effective-from YYYY-MM-DD --reason "Owner reviewed the cutover configuration"
python manage.py cutover_financial_fields --station STATION_ID --owner OWNER_ID \
  --effective-from YYYY-MM-DD --reason "Owner reviewed the cutover configuration" --apply
```

Repeat the preview to confirm there are no active undated fields left for the station.
A retry after successful publication is a no-op. Already dated keys and undated inactive
fields are outside the cutover. Historical versions retain their unknown dates, and
existing facts keep their original field version and classification. Days before cutover
continue to require explicitly supported dated configuration for use of a configured
field on a new fact. Verify the applicable POS, customer, and expense options on the
selected cutover trading date before releasing manager entry.

## December 2026 operational pilot gate

1. Agree the first live trading date with the station owner (proposed **14 December
   2026**). The pilot ends **31 December**. Both daily forms are due at noon
   Africa/Lagos on the following day. A late submission remains valid and is
   marked late. Keep September–November workbook imports in Historical Imports.
2. Stop any scheduled `deliver_alert_notifications` jobs before rollout. Retain
   in-platform alert refresh. For a cutover station, detection creates no new
   outbound items and the delivery worker cancels pending or failed items without
   sending. Preserve the outbox and previously recorded deposits and evidence.
3. Back up PostgreSQL and matching private evidence versions. Rehearse the migration
   plan and rollback against an isolated restore. Use a direct connection for
   PostgreSQL dumps and maintenance, and run one migration job through 0071.
   Run `manage.py check --deploy --fail-level ERROR`, verify the private bucket
   sentinel via `/health/ready/`, and inventory evidence with
   `manage.py check_evidence_storage`. Confirm the candidate's
   HTTPS hosts, trusted origins, login/CSRF, and the frontend `/api` rewrite.
   Stage the candidate without moving traffic. Follow DEPLOYMENT.md for runtime
   settings and the release environment checks.
4. Confirm the dated equipment list and mappings in owner settings before any
   pilot entry. Reconcile the documented four pumps, eight nozzles, and three
   tanks with the station register. The equipment conversion command in
   DEPLOYMENT.md is a preview unless `--apply` is supplied. Use it only if that
   conversion is still needed. Record each verified cutover opening from Dad's
   signed readings using the exact date and equipment IDs in **Settings →
   Verified initial readings**. Confirm PMS and AGO selling prices and landing
   costs and the dated per-product reconciliation settings. Raw physical
   discrepancy tolerance is 1 L, revenue comparison tolerance is NGN 1,000,
   and delivery difference tolerance is zero. The adjusted estimate remains
   separate from the raw stock difference. Independent dispenser test volumes
   are recorded in litres with a reference in **Physical reconciliation**;
   their signed difference is displayed separately and never changes stock
   or reported sales. Do not configure an under-delivery target.
5. Preview and apply the financial-field cutover above, using the same first live
   date. Confirm the available POS, customer and expense fields as the pilot
   manager. Then preview and apply the operational cutover with the same IDs and
   date, while pilot entry is still held:

   ```sh
   python manage.py configure_operational_cutover --station STATION_ID --owner OWNER_ID --date 2026-12-14
   python manage.py configure_operational_cutover --station STATION_ID --owner OWNER_ID --date 2026-12-14 --apply
   ```

   The command refuses a missing opening, missing dated equipment, affected
   closed month, or existing stage activity at or after the boundary. Resolve
   those conditions with the owner before opening entry. A retry with the same
   date is a no-op. The cutover is retained as the historical boundary.
6. Give the first-week operator a named manager account with explicit station
   access, and retain a separate owner account. Confirm both forms, the full
   opening checklist, photo validation and retake, late capture, and a manager
   correction proposal that leaves the official record unchanged until authorized
   publication. Check reported deposits, the absence of bank reconciliation and
   verification actions, and suppressed mail. Run physical then financial
   recalculation via the owner workflow and compare raw and reported figures.
   Keep candidate write tests on an isolated fixture. After the first week,
   authorize the incoming manager, use owner draft handover for unfinished work,
   and review station permissions and active sessions.
7. Keep December open. The pilot guard disables closure on cutover stations
   until the January closure feature is ready. January requires owner-only close
   after all in-scope issues are resolved, with documented remarks allowed
   without changing the original figures. Weekly review is a recommendation.

The field cutovers and pilot restrictions are station-scoped. Existing stations
without an operational cutover retain their accepted behavior until configured.
