# Omesh improvement progress

Resume here. Read `OMESH_ENGINEERING_DECISIONS.md` first, then `git status` in both repositories.

- Branch in both repositories: `improve/integrity-and-ux`
- Baseline: backend `bb0e09a`, frontend `20ccea4` (same content as `origin/main` `43eefd0`)
- Baseline tests: backend 363 run, 345 passed, 18 PostgreSQL-only skips (SQLite); frontend unit 16 passed; browser 44 of 45 passed

| Stage | State |
|---|---|
| 0 Discovery | Done |
| 1 Accounting integrity | Both reviews' findings fixed, backend c143559..e9bb8b6. SQLite 480 run, 20 PostgreSQL-only skipped; PostgreSQL 241 run, none skipped. Third, narrow independent review in progress |
| 2 Manager experience | Built, frontend d852a69..5d708eb. Lead reviewed screenshots |
| 3 Owner experience | Built, frontend 62212bb..bff3c3b; update to backend e9bb8b6 and combined browser run in progress. Last full browser run: 66 passed, 4 failed (demo.spec.js, being fixed), 6 historical skipped |
| 4 Engineering quality | Backend scripts, README and test workflow done; quick start tried from a clean copy. The workflow has not run on GitHub. Frontend workflow and removal of 13 unused component files wait for the owner work |
| 5 Full acceptance | Not started |

## Open follow-ups
- Decide whether to delete the obsolete `frontend/` copy in the backend repository. Nothing starts or tests it now.
- Rerun every suite against the final commits of both repositories.
- Historical browser tests (6) need a populated PostgreSQL review database.
- Server gaps, not yet built: a list of proposed corrections (the page scans three months); a total for expected cash in period reports; effect preview before publishing a correction.

- After the fix: a short third review limited to the shortage-hiding paths.

## Deployment notes
- Deploy the backend with or before the frontend.
- Then run `manage.py retry_calculations --station ID --owner ID --outdated` for each station (preview), and again with `--apply`.
- Migration 0072 was amended before any release. Recreate development databases that ran the earlier version.

## Not tested
Real phones and cameras, screen readers, real managers, production.
