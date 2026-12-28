# Omesh improvement progress

Resume here. Read `OMESH_ENGINEERING_DECISIONS.md` first, then `git status` in both repositories.

- Branch in both repositories: `improve/integrity-and-ux`
- Baseline: backend `bb0e09a`, frontend `20ccea4` (same content as `origin/main` `43eefd0`)
- Baseline tests: backend 363 run, 345 passed, 18 PostgreSQL-only skips (SQLite); frontend unit 16 passed; browser 44 of 45 passed

| Stage | State |
|---|---|
| 0 Discovery | Done |
| 1 Accounting integrity | Done, backend c143559..19430c3 |
| 2 Manager experience | Done, frontend d852a69..63203ae |
| 3 Owner experience | Done, frontend 62212bb..e81dd4d |
| 4 Engineering quality | Done, except deleting the obsolete `frontend/` copy (owner decision). GitHub test workflows have not run |
| 5 Full acceptance | Done locally: see `OMESH_ACCEPTANCE_REPORT.md` |

## Open follow-ups
See "Before production" and "Known limits" in `OMESH_ACCEPTANCE_REPORT.md`.

## Deployment notes
- Deploy the backend with or before the frontend.
- Then run `manage.py retry_calculations --station ID --owner ID --outdated` for each station (preview), and again with `--apply`.
- Migration 0072 was amended before any release. Recreate development databases that ran the earlier version.

## Not tested
Real phones and cameras, screen readers, real managers, production.
