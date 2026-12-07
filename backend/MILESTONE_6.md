# Milestone 6 — historical integrity and oversight

Physical and financial invalidation create station-locked recalculation
obligations for affected submitted dates. Ordinary and range calculations update
the same ledger; failed attempts remain visible. Migration 0053 backfills
identifiable dates lacking a matching current result. Range retries process dates
chronologically and physical before financial; a failed physical step leaves its
financial step unavailable. A corrected historical reading can supply a new
inherited opening to a later calculation, with the new source ID recorded in its
result. Original submitted readings, evidence and earlier result versions remain
unchanged. Missing trading dates and unreviewed sources remain unavailable.
Frozen ambiguity-resolution impacts remain separate and are not reconstructed
from current settings.

An owner can inspect, close and reopen a station month through audited,
idempotent events. Inspection reports missing submissions, incomplete results
and detected discrepancies. Closing with unresolved conditions requires explicit
acknowledgement; closure does not certify those conditions as complete. A shared
station-locked guard rejects affected corrections, historical attestations, dated
configuration changes and banking changes until affected closed periods reopen.
Direct and automatic calculation publication and banking snapshot or verification
writes are blocked under the station lock while a period is closed. Any
recalculation that would invalidate data in a later closed period also requires
reopening. Range retries report blocked dates, while existing obligations and
inspection events remain available and unchanged. The closing policy is
provisional pending owner approval.

Station owners and supervisors can refresh and review persistent condition alerts. Detection
covers known physical, calibration, delivery, inventory, financial, cash,
banking, missing-submission, correction-review, ambiguity and calculation
conditions. Acknowledgement records review without changing the underlying
condition. Resolution requires the detector to report that the condition is no
longer active. If required inputs become unavailable, prior alerts are retained
rather than silently cleared. Each recurrence has a new generation.

Station-scoped notification recipients and a persistent, deduplicated email
outbox are owner-configured. The `refresh_station_alerts` command scans a bounded
station/date range, including deadlines that become overdue without a new write;
`deliver_alert_notifications` retries pending and failed notifications for one
station. Email delivery failure cannot roll back submitted facts. Outbox entries
can be sent more than once if a process crashes after a mail provider accepts a
message but before the database records success; provider-side idempotency is not
assumed. Post-commit detection failures are logged and require a scheduled refresh
or operator retry. The scheduler, production email provider and alert thresholds
remain deployment and owner-policy decisions. Owner access is required to
configure recipients or inspect the outbox.

This implementation requires consolidated independent acceptance, especially
for cross-period dependency propagation, closure bypasses and production worker
and crash behavior. PostgreSQL workflow tests exercise concurrent calculation,
closure and alert/outbox deduplication.
