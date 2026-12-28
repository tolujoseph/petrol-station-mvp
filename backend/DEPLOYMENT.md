# Deployment and rollback

The checkout contained Django configuration and a Cloud Run target in the
handover brief. No existing Cloud Run manifest or Docker build was present.
The backend Dockerfile packages the locked environment, Gunicorn, collected
static assets and Django. Build using the backend directory as context,
target `linux/amd64`, and record the image digest. Cloud Run terminates TLS
and supplies `PORT`. Container-local storage is ephemeral, so production
must use external PostgreSQL and private Cloud Storage.
[Cloud Run container contract](https://docs.cloud.google.com/run/docs/container-contract)

## Runtime configuration

| Setting | Deployment value |
| --- | --- |
| `DJANGO_PRODUCTION` | True in the image, enables production startup validation. |
| `DJANGO_DEBUG`, `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS` | Debug off, generated secret from Secret Manager, explicit served hosts. |
| `DJANGO_DB_ENGINE`, `DJANGO_DB_NAME`, `DJANGO_DB_USER`, `DJANGO_DB_PASSWORD`, `DJANGO_DB_HOST`, `DJANGO_DB_PORT` | PostgreSQL, dedicated database and service user, secret credential and restricted endpoint. |
| `DJANGO_DB_SSLMODE` | `verify-full` with appropriate CA and hostname for a direct TCP connection. For a Unix-socket connector, verify the connector's encrypted upstream transport. |
| `DJANGO_CORS_ORIGINS`, `DJANGO_CSRF_TRUSTED_ORIGINS` | Explicit HTTPS frontend origins. Prefer same-site HTTPS hosts for cookie-based separation. |
| `DJANGO_TRUST_PROXY_SSL_HEADER`, `SECURITY_TRUSTED_PROXIES` | Enable only after verifying the runtime peer and edge header handling. |
| `DJANGO_HSTS_INCLUDE_SUBDOMAINS`, `DJANGO_HSTS_PRELOAD` | Enable only when the domain owner confirms HTTPS policy and preload eligibility. |
| `DJANGO_EVIDENCE_BUCKET`, `DJANGO_EVIDENCE_HEALTH_OBJECT` | Dedicated private bucket and pre-created sentinel object key. |
| `DJANGO_SMTP_HOST`, `DJANGO_SMTP_PORT`, `DJANGO_SMTP_SSL`, `DJANGO_SMTP_USER`, `DJANGO_SMTP_PASSWORD`, `DJANGO_FROM_EMAIL` | Approved TLS SMTP transport, secret credentials and a verified sender. Defaults to STARTTLS if SMTP is configured. |
| `SECURITY_LOGIN_ATTEMPT_LIMIT`, `SECURITY_LOGIN_WINDOW_SECONDS`, `SECURITY_EXPORT_LIMIT_PER_HOUR`, `SECURITY_MONITOR_WINDOW_MINUTES`, `SECURITY_MONITOR_THRESHOLD`, `SECURITY_AUDIT_RETENTION_DAYS` | Approved operational limits and retention window. |

Set bucket public-access prevention and uniform bucket-level access. Grant
the web service identity only the necessary object permissions. Preserve
object versions and configure approved retention. Use infrastructure
encryption at rest for PostgreSQL, Cloud Storage, logs and backups, with
separately governed keys if required. Use versioned secret references and
verify service account access. [Cloud Run secrets](https://docs.cloud.google.com/run/docs/configuring/jobs/secrets)

## Rollout

1. Back up PostgreSQL and the matching evidence versions. Confirm the
   previous image and migration compatibility before proceeding.
2. Run `python manage.py check --deploy --fail-level ERROR` with the
   intended secure settings and review warnings for the intended domain policy. Use a single migration job with its own identity
   to run `migrate --plan` and `migrate --noinput`.
3. Start an isolated candidate revision. Verify `/health/live/` and
   `/health/ready/`, with the latter testing database and evidence storage.
   Exercise browser login, CSRF, private evidence upload/download/recovery,
   role isolation, report formats, audit events and monitoring.
4. Configure scheduled jobs for bounded station/date alert refreshes and
   station outbox delivery. Configure job failure and overdue backlog
   alerts independently of HTTP probes. Review mail provider deduplication
   and retry behavior before enabling recipients.
5. Move traffic only after the checks and recovery exercise pass. For
   rollback, point traffic back to the previous digest if its schema is
   compatible. Keep new committed facts. If schemas diverge, use a forward
   fix or an independently restored database to reconcile post-backup facts
   before making any change to the source database.

The production configuration, services, credentials and network behavior need
verification in the release environment. Local verification status is in
[RELEASE_READINESS.md](RELEASE_READINESS.md).

### Results saved before the current checks

Each saved physical and financial result carries `payload_version`. Results with an
earlier version, or none, lack current figures and checks, and some hold a raw fuel
difference worked out before own use and returns were taken out. Deployment does not
alter them; the owner sees `calculation_outdated`. For each station, preview:

    python manage.py retry_calculations --station ID --owner OWNER_ID --outdated

Each line shows the saved and new fuel, sales and cash differences; nothing is written.
Repeat with `--apply` to replace them, using `--limit` (default 31 days) to work in batches.
Each day is replaced in its own transaction. Earlier physical and financial results
stay in history. If a day fails, its earlier result stays current and the command
exits with an error. Days in a closed month are listed and left alone. Repeating
the command changes nothing already replaced.

### Before the pilot: record every tank's capacity

Record the capacity of every tank before the first pilot day. Without it an impossible
tank reading or delivery cannot be told from a real one, and the owner sees
`tank_capacity_missing` for that tank each day.

### Do not reverse migrations 0072 to 0075

Reversing 0075 deletes managers' confirmations of a lower meter reading. Reversing 0074 deletes the record of withdrawn meter replacements, so withdrawn ones
would apply again. Reversing below 0072 also deletes the "none" and "Not sure" answers
and the replaced-meter marks. If the database must go back, restore the backup taken
before the migration instead of reversing it.

### Schedule the calculation retry

One request recalculates at most 14 later days, and a failed calculation stays pending.
Schedule this for every station, for example hourly, using the platform's job
scheduler; the application does not schedule it:

    python manage.py retry_calculations --station ID --owner OWNER_ID

It is safe to repeat and exits with an error if a day fails again, which should raise
the job-failure alert.

## Existing Omesh Cloud Run service

The existing service uses the Secret Manager `petrol-station-database-url` Neon
connection URL. `DATABASE_URL` takes precedence over the split database variables
and preserves TLS/channel-binding and transaction-pooler settings.

Stage without moving traffic using
`EVIDENCE_BUCKET=petrol-station-evidence-869202842466 python3 scripts/stage-gcp.py`
from the repository root. The bucket must already be private, have its sentinel
at `_health/sentinel`, and allow the existing runtime service account object access.
The script preserves the service's secret key and origin configuration. Migrations
are deliberately a separate step; back up first and rehearse them on a restore.

Migration 0063 preserves the existing named POS, credit, transfer, expense and
deposit columns as financial field versions. It leaves old tables untouched.
Ambiguous classifications stop migration for explicit review. Existing users retain
their station access and passwords; sessions require signing in again because the
upgrade includes access state in the session hash. Do not invent tank capacities,
pump mappings, nozzle counts or opening readings during deployment. Configure them
with the owner before relying on physical reconciliation.

Keep the previous revision recorded and route traffic explicitly to the validated
revision only after the production migrations, health checks, authenticated reads
and coordinated frontend checks pass. A no-traffic revision still uses the live
database: acceptance writes belong on isolated fixtures, not the live station.

If SMTP is not configured, the production mail backend fails explicitly and
notifications remain retryable. It never prints notification contents or marks
console output as delivered. Configure the approved sender and SMTP credentials
before enabling scheduled email delivery; dashboard alerts remain available.

### Confirmed equipment cutover (7 December 2026)

The owner confirmed four physical pumps and eight nozzles. PMS Pump 1 draws from
Pit 1, PMS Pumps 2 and 3 from Pit 2, and the AGO pump from Pit 3. Pair the old PMS
meter records 1–2, 3–4 and 5–6 respectively; pair the two old AGO records together.
`configure_omesh_equipment --station 1 --actor omesh-owner --effective-from 2026-12-07`
rehearses this conversion without committing. Add `--apply` for the cutover.
The command preserves all legacy pumps/readings/evidence, deactivates the old meter
records, creates explicitly labelled nozzles and dated pump mappings, and records
an equipment snapshot. It rejects conflicting existing equipment or stage revisions.

Tank capacity is optional: an unconfigured capacity does not block reconciliation.
Capacity utilisation remains unknown; supplied invalid capacities and readings
above a known capacity still require review. Do not invent opening readings.

Use a direct (unpooled) Neon connection for backups and management commands.
The direct hostname omits `-pooler`; keep credentials and TLS options unchanged.
`pg_dump` changes session settings and must not run through the application's
transaction pool. Keep the original custom dump; if restoring to stock PostgreSQL,
provider-specific `pg_attver` column metadata may need stripping from the local SQL
copy only. Never change source records or the original backup for this compatibility.
The conversion also carries forward existing calibration rates and physical/money
tolerances into per-product settings. The old unused adjustment tolerance is not
reinterpreted; the upgrade's explicit calibration-rate tolerance default applies.
