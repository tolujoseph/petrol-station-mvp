# Backup and restoration

A recovery point comprises PostgreSQL data and the matching private evidence
objects or their retained versions. Archive security events separately.
Assign an operator and agree RPO, RTO, retention, encryption keys and restore
frequency before launch.

## Capture

1. Record application image digest, migration head, database recovery time,
   evidence inventory, bucket version policy and protected archive locations.
2. Keep managed PostgreSQL backups and point-in-time recovery enabled.
   For a logical drill use `pg_dump --format=custom --no-owner --file=database.dump DB`
   with a read-only backup identity. Capture evidence versions and SHA-256
   manifest at the same application checkpoint. A short write pause is the
   simplest way to bind the two artifacts during a drill.
3. Encrypt both artifacts, restrict restore access, validate the uploaded
   backup checksums and monitor backup freshness.

## Isolated restore

1. Create an empty isolated database and private evidence target. Disable
   outbound notifications in the restore environment. Restore with
   `pg_restore --exit-on-error --no-owner --dbname=RESTORE_DB database.dump`.
2. Restore evidence with the original storage keys and configure the restored
   application to use only those copies. Run `python manage.py showmigrations`,
   `python manage.py check` and `python manage.py check_evidence_storage`.
3. Verify official and historical revisions, access grants, a cross-tenant
   denial, archived security event access, financial and bank allocations,
   and evidence checksums by downloading through the authorised API.
   Compare counts and sample authoritative monetary values with the source.
4. Record timing and discrepancies. Test rollback or cutover separately.
   Keep the original database and retain writes made after the recovery point
   until reconciled.

Evidence inventory is read-only and lists missing references and candidate
orphans across stage, bank, recovery and legacy reading evidence. Active
uploads can appear as candidates. Repeat the inventory with writes paused
against the current database and backup references, then quarantine approved
objects before applying retention or deletion. Recover missing/corrupt data
from a byte-identical original via the appropriate recovery endpoint.
