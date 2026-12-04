# Security controls and operating responsibilities

## Identity and boundaries

Django sessions and CSRF protect browser requests. Managers capture daily
facts, owners configure and review their assigned stations, and supervisors
use alert workflows. An active organisation membership and station assignment
must match the role. A legacy station retains its explicit original user
assignments pending a platform administrator's audited ownership decision.
Platform administrators create organisations, attach legacy stations and
suspend organisations. Account role, activation, password and permission
changes use supported admin or application paths. Grant, permission and
account changes invalidate affected sessions. Tenant staff with Django model
permissions have narrowly scoped read-only admin views. The platform
superuser is a separate trusted operator with broader Django admin access.

Station checks use the selected station and resource ownership together.
Stage, banking, closure, calculation publication, failure-ledger writes and
manual alert refresh lock the station before the relevant account and recheck
current grants and the access version. Range recalculation rechecks each
trading date. Locks are held through writes, and PostgreSQL no-key lock mode
allows concurrent foreign-key reference checks for audit records. A committed
business mutation may schedule a separate system alert evaluation. System
evaluation also has an explicit operator entry point. A manual request with
revoked access cannot fall back to system evaluation. For organisation-wide
offboarding, a station owner needs access to each affected assignment. Privileged
background commands receive an explicit station from infrastructure controlled
by operators. Outbox delivery checks recipient, alert, generation and
organisation eligibility.

Access administration acquires write locks in organisation, station, account,
and grant order. Account-only changes such as password resets and deactivation
serialize on the account row and audit within that transaction. PostgreSQL
uses `FOR NO KEY UPDATE` for explicit non-key write locks, with joined
offboarding queries locking only their grant rows. This allows the deferred
audit foreign-key checks to take `FOR KEY SHARE` on referenced rows. A
grant change still updates the account's access version synchronously. Both
updates prevent stale sessions and preserve their independent audit events.

Following the write-boundary corrections, PostgreSQL RLS remains deferred.
Django uses one runtime database identity across
session authentication, requests, operator commands and background processing.
Per-request RLS would require transaction-local tenant context, policies for
all legacy and new tables, explicit privileged routes and validation under
connection reuse. The shared identity can access rows across organisations if
application checks are bypassed or the identity is compromised. Compensating
controls include station-scoped querysets, relationship validation, row locks, restricted
admin and audited access changes. Use separate migration, runtime, archive
and backup identities and keep direct database access private.

## Security events and monitoring

Security events are separate from business correction history. Structured
events include UTC time, event UUID, actor/role, tenant scope, resource,
source IP, user agent, server-generated correlation UUID, status and outcome
where available. Passwords, tokens, raw bodies and raw query strings are
excluded; query metadata uses an allowlisted set. Keep infrastructure request
logging free of credentials and sensitive URL parameters as well.

Preflight failure returns 503. Successful reads require completion logging
before response delivery. Streaming audit status records the stream starting.
Access administration writes its security event inside the business
transaction. Post-commit completion failures for captured facts keep the
committed rows, emit a structured error, and set
`X-Security-Audit: incomplete`. Reconcile these requests by correlation ID.

`SECURITY_TRUSTED_PROXIES` specifies immediate proxy CIDRs. Configure the
proxy to overwrite the forwarded protocol header and append its observed
client peer to the forwarded address chain. Keep direct ingress restricted.
Forwarded TLS is opt-in and requires an explicitly trusted peer. Authentication
and export throttles use recent audit counts. Requests arriving together can
pass the same threshold check. Apply a gateway rate limit for hard concurrency
or distributed abuse limits. `/api/security/monitor/` aggregates failed
authentication, denied requests, export volume, access changes and unfinished
audits. Configure alerting separately for the structured preflight/completion
failure messages, the monitor thresholds, outbox backlog and failing probes.

Security event rows are append-only through the application. Direct SQL,
database ownership and backups sit outside these protections. At rollout,
grant runtime SELECT/INSERT on the audit table and deny UPDATE/DELETE/TRUNCATE
using a separate schema owner. Use `export_security_audit_archive` to stream
events older than `SECURITY_AUDIT_RETENTION_DAYS` to a restricted archive.
Export retains source rows. Any approved purge requires a separate operator
identity after manifest/digest, restore, retention and legal-hold checks.
Archive access and purge need an independent operator log. Use protected,
retention-locked storage under a separate operator identity and alert on
unexpected changes. The archive command is an offline operating interface
and should run in a private job with the destination protected from job logs.

Organisational requirements include named access approvers, periodic access
reviews, incident response ownership, retention and privacy approval,
managed infrastructure logging and restore exercises. Record changes to IAM,
secrets, proxy trust, logging, retention and runtime configuration in the
protected infrastructure change log. Technical controls
alone do not establish SOC 2 compliance or certification.
