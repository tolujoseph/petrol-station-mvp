# Omesh improvement progress

Resume here. Read `OMESH_ENGINEERING_DECISIONS.md` first, then `git status` in both repositories.

- Branch in both repositories: `improve/integrity-and-ux`
- Baseline: backend `bb0e09a`, frontend `20ccea4` (same content as `origin/main` `43eefd0`)
- Baseline tests: backend 363 run, 345 passed, 18 PostgreSQL-only skips (SQLite); frontend unit 16 passed; browser 44 of 45 passed

| Stage | State |
|---|---|
| 0 Discovery | Done |
| 1 Accounting integrity | Findings of three independent reviews fixed, backend c143559..7f9e683. SQLite 497 run, 20 PostgreSQL-only skipped; PostgreSQL 257 run, none skipped. Final short review in progress |
| 2 Manager experience | Built, frontend d852a69..5d708eb. Warning for impossible readings in progress |
| 3 Owner experience | Built, frontend 62212bb..0332520. Combined browser run against backend e9bb8b6: 87 passed, 6 historical skipped. Undo of a meter replacement and new warnings in progress |
| 4 Engineering quality | Scripts, README, test workflows in both repositories (not yet run on GitHub), 13 unused components removed |
| 5 Full acceptance | Not started |

## Open follow-ups
- Decide whether to delete the obsolete `frontend/` copy in the backend repository. Nothing starts or tests it now.
- Rerun every suite against the final commits of both repositories.
- Historical browser tests (6) need the original September, October and November 2026 workbooks and any review decisions file. Only November was found by name; not opened.
- Server gaps, not yet built: a list of proposed corrections (the page scans three months); a total for expected cash in period reports; effect preview before publishing a correction.

- After the fix: a short third review limited to the shortage-hiding paths.

## Deployment notes
- Deploy the backend with or before the frontend.
- Then run `manage.py retry_calculations --station ID --owner ID --outdated` for each station (preview), and again with `--apply`.
- Migration 0072 was amended before any release. Recreate development databases that ran the earlier version.

## Not tested
Real phones and cameras, screen readers, real managers, production.
