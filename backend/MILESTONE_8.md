# Milestone 8 — security and release preparation

| Area | Implementation and verification |
| --- | --- |
| PostgreSQL | The psycopg backend and isolated PostgreSQL 17 cluster exercised fresh migrations, historical transitions and threaded workflows. Competing drafts, duplicate submits, corrections, allocations, calculations, closure, notification outbox creation and access revocation have regression coverage. |
| Tenancy | Active organisation memberships and explicit station assignments gate scoped access. A reasoned attachment workflow preserves active legacy users and requires verified ownership. Role, account, grant and permission changes invalidate existing sessions. |
| Security audit | Request preflight/completion, account/grant changes, login/logout, sensitive reads and exports are recorded separately from business audit. Browser login rotates CSRF, proxy trust is explicit, and read and mutation failure behavior has regression tests. |
| Evidence | Private access endpoints verify digests and allow audited matching-byte recovery. Cloud Storage configuration uses private objects, unique writes and a readiness sentinel. The storage inventory command reports orphan candidates and missing references. |
| Operations | Gunicorn image configuration, static collection, production settings validation, TLS SMTP, structured application log output, probes and station jobs. Local PostgreSQL recovery drill restored data and an evidence file into isolated targets. |

[SECURITY.md](SECURITY.md) records the RLS decision, monitoring, retention and
operator responsibilities. Deployment and restore procedures are in
[DEPLOYMENT.md](DEPLOYMENT.md) and [BACKUP_RESTORE.md](BACKUP_RESTORE.md).
The [release register](RELEASE_READINESS.md) records outstanding production
verification and independent acceptance.

The targeted acceptance changes cover calculation and alert authority at commit
boundaries, deterministic revocation ordering, secondary-station draft handover,
explicit platform capabilities and bounded date handling. The shared database
runtime identity remains an infrastructure trust boundary. See
[SECURITY.md](SECURITY.md) for the RLS reassessment.
