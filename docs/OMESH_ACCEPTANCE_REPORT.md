# Omesh acceptance report, 28 December 2026

Backend `19430c3`, frontend `e81dd4d`, branch `improve/integrity-and-ux` in both repositories. Local machine only. Nothing pushed or deployed.

**Local acceptance: CONDITIONAL GO. Production: NO GO.** Conditions are listed below.

## Tests on these commits
| Suite | Result |
|---|---|
| Backend, SQLite | 510 run, 0 failed, 20 skipped (PostgreSQL-only) |
| Backend, PostgreSQL 19, UTF-8 | 510 run, 0 failed, 0 skipped |
| Frontend unit, lint, build | 65 passed; clean; builds |
| Browser, phone and desktop | 91 passed, 0 failed, 6 skipped (historical, need the source workbooks) |
| Package audit | 0 known vulnerabilities |

## Acceptance matrix
| Case | Result | Note |
|---|---|---|
| A01 Isolation, lifecycle | PASS | |
| A02 Cutover, openings | PASS | Rehearse on a copy of production data |
| A03 Physical arithmetic | PASS | |
| A04 Financial facts | PASS | |
| A05 Revenue, cost, cash | PASS | |
| A06 Evidence, corrections, concurrency | PASS | |
| A07 Historical import | BLOCKED | Backend tests pass; no recomputation from the original workbooks |
| A08 Reporting, pilot limits | PASS | Family reviewer access undecided |
| A09 Integrity, access, migration | PARTIAL | Upgrade of populated PostgreSQL tested to 0072-0074; no backup and restore rehearsal, no cloud evidence storage |
| A10 Release | BLOCKED | No production check, real phone or real manager |

## Independent review
Four backend passes, up to `7f9e683`. All critical and high findings were fixed. The last two commits (`8bfeb16`, `19430c3`) were checked by the lead and by tests, not by the independent reviewer. The frontend had no separate independent code review.

## Before production
1. Resolve the reading-setup 404 reported on 21 December.
2. Confirm the cutover date and verified openings for 8 nozzles and 3 tanks.
3. Record all three tank sizes for the first pilot day. Without them impossible readings cannot be caught.
4. Confirm prices, landing costs, named payment lines and equipment mappings.
5. Confirm the production database uses UTF-8. Back up database and evidence, and rehearse the restore and the upgrade.
6. Deploy the backend with or before the frontend, then run `retry_calculations --outdated` for each station: preview, then `--apply`. Schedule `retry_calculations`.
7. Try a full day on a real phone with the real manager, including a dropped connection.
8. Run the historical checks with the original workbooks.
9. Restore a backup rather than reversing migrations 0072-0074.

## Known limits
- See D11 for what the software cannot detect. Believable wrong readings within tank size are among them.
- No list of waiting corrections beyond three months, and no figures preview before publishing one.
- A price change resting on an impossible reading carries its warning on its own page, not in the list.
- Tank sizes for past days are entered one day at a time.
- Not tested with a screen reader.

Business questions: `OMESH_ENGINEERING_DECISIONS.md`.
