# Milestone 2 — two-stage submissions

The implementation is subject to independent acceptance. The original master
requirements and Milestone 1 remain authoritative. API request examples and
frontend integration requirements are in `API.md`.

| Requirement | Implementation | Verification |
| --- | --- | --- |
| M2-DAY-01: unique station/trading date, two independent stages, Lagos noon and late status | `TradingDay`, `StageRevision`, `stage_deadlines`, `TradingDayView` | `test_stage_foundation`, `test_deadline_and_following_morning` |
| M2-REV-01: draft, submitted, official latest, audited correction and stale-write guard | stage endpoints; station lock, unique draft, version and predecessor checks | `test_revision_history_and_transactional_invalidation`, `test_required_photos_and_stale_edits_preserve_draft`, `test_duplicate_submission_and_same_key_changed_evidence` |
| M2-OPS-01: nozzle/tank readings, inherited openings, missing versus zero, gaps and dated mappings | `StageReading`, `opening_for`, equipment snapshots and mappings | `test_independent_stages_evidence_and_opening_inheritance`, `test_legacy_tank_opening_and_report_supersession`, `test_dated_snapshot_and_mapping_survive_later_configuration`, `test_historical_unknown_equipment_is_not_fabricated` |
| M2-OPS-02: independent deliveries and non-sales fuel movements | `StageDelivery`, `StageMovement` | `test_multiple_deliveries_and_classifications_are_preserved` |
| M2-FIN-01: independent cash and classified financial facts | `StageFinancialFact`, stage draft validation | `test_independent_stages_evidence_and_opening_inheritance`, `test_deadline_and_following_morning` |
| M2-EVD-01: required reading photographs, station authorization, immutable submission, safe retry | `StageEvidence`, `EvidenceView`, `EvidenceDownloadView` | `test_required_photos_and_stale_edits_preserve_draft`, `test_independent_stages_evidence_and_opening_inheritance`, `test_evidence_retry_and_failed_storage`, `test_database_failure_cleans_written_evidence` |
| M2-SAFE-01: preserve facts despite unavailable calculations, invalidate historical results without deletion, honest reports | `invalidate_after_revision`, `official_report_entries`, immutable submitted revisions | `test_revision_history_and_transactional_invalidation`, `test_historical_correction_marks_inherited_opening_stale`, `test_legacy_tank_opening_and_report_supersession` |
| M2-ACCESS-01: station isolation and configuration protections | station-scoped endpoints, locks and `protect_results`; stage models are not exposed through admin | `test_foreign_equipment_and_missing_values_are_rejected`, Milestone 1 permissions tests |
| M2-MIG-01: preserve legacy data without inventing stage records | additive migrations 0023–0029 | `StageMigrationTests`, `LegacyMigrationTests`, full test database creation |

Legacy combined entries remain distinct from stage records. On a date with a
submitted stage, reports treat the new day as unavailable instead of presenting
the legacy combined result as current; previously stored legacy results are
retained. First-time stages do not fabricate legacy nozzles or mappings.
Snapshots record observed active equipment from their effective date forward;
legacy activation histories are unavailable and are reported as unknown rather
than manufactured. When no dated snapshot exists, submission is blocked while captured drafts and evidence remain intact. An owner can make a reasoned, versioned, station-scoped attestation for the exact date; it does not backfill other dates. Current snapshots and historical attestations enforce every listed reading and photograph.

The APIs mark new-stage reconciliation unavailable. Physical reconciliation is
Milestone 3, configurable financial fields and financial reconciliation are
Milestone 4, full downstream recalculation is Milestone 6, and PostgreSQL
concurrency verification and hardened private object storage are Milestone 8.
SQLite tests do not prove PostgreSQL locking semantics. File storage is not
transactional with the database; ordinary post-write database failure cleans up
its file, but process crashes or storage failures can leave orphan files and
require later storage reconciliation. Business decisions recorded in
`MILESTONE_1.md` remain open.

## Independent audit remediation

| Finding | Protection | Regression evidence |
| --- | --- | --- |
| M2-AUD-01 | Unknown equipment cannot be submitted; owner attestations are dated, station-scoped, reasoned and versioned. | `test_historical_unknown_equipment_is_not_fabricated`, `test_historical_attestation_is_owner_only_station_scoped_and_versioned` |
| M2-AUD-02 | Legacy create, edit, delete, evidence upload, finalise and calculation retry writes return 410. Legacy facts and evidence remain readable. Demo setup uses the stage APIs. | `test_legacy_writes_are_disabled_but_records_remain_readable`, `test_seed_demo_first_day_and_next_day` |
| M2-AUD-03 | Each first replacement stage requires an explicit submitted legacy ID and reason. Unreplaced legacy facts are referenced by `legacy_source`; report totals count each date once. | `test_legacy_transition_requires_lineage_reason_and_keeps_other_stage`, `test_preexisting_stage_with_unlinked_legacy_can_be_corrected_without_overwrite` |
| M2-AUD-04 | Owners hand drafts to active same-station managers with actor, source, target, reason and timestamp. Version increment rejects stale writes; retry uses a UUID. | `test_owner_handover_preserves_facts_evidence_and_rejects_stale_writes`, `test_handover_rolls_back_ownership_and_audit_on_database_failure` |

Migration 0027 is additive. Existing stages have null `draft_owner`, interpreted
as their original creator, so their facts and evidence remain unchanged.
Pre-existing stages that coincided with a legacy entry before explicit lineage
are marked `legacy_lineage_unresolved` on retrieval; they are not rewritten or
assigned an invented explanation. A new correction can link the legacy entry
with an explicit reason. Legacy workflow tests that expected writable combined
entries or optional photos were updated to the authorised replacement contract;
historical reporting and calculation fixtures still exercise retained records.

Migration 0028 flags pre-existing submitted operational revisions without an
equipment snapshot or attestation for owner review. It preserves their submitted
facts and evidence, exposes them as `incomplete` rather than official, and keeps
them in report completeness with an explicit reason. After owner attestation a
new correction references the original revision; no historical state is invented.
Coverage: `ExistingUnverifiedStageMigrationTests` and
`test_preexisting_unverified_stage_is_incomplete_and_can_be_corrected`.

Migration 0029 flags submitted stages created before explicit legacy lineage
where a same-date legacy submission exists. Their facts and evidence remain
unchanged and retrievable; they are incomplete until a new correction names
the legacy source and reason. Coverage: `ExistingLegacyLineageMigrationTests`
and `test_preexisting_stage_with_unlinked_legacy_can_be_corrected_without_overwrite`.

Remediation verification: the full suite ran 134 tests (133 passed; one
PostgreSQL-specific test skipped). Django system checks and migration
consistency checks passed. Fresh and representative legacy migration tests,
including preservation and review flags across migrations 0027–0029, ran in
disposable test databases. SQLite does not establish PostgreSQL lock guarantees.

## Evidence replay and recovery integrity

An idempotent draft upload replay now verifies that stored bytes exist and match
the immutable SHA-256 before returning success. Missing copies and hash conflicts
return 409; storage service errors return 503. The same verification covers
reading, delivery and financial evidence, downloads, initial uploads and all
attached evidence during submission. Missing or corrupt copies may be restored
without changing existing objects. Owners can recover submitted or draft evidence;
current draft owners can recover their drafts. Recovery requires the original
matching bytes, writes a distinct storage object, verifies it before success,
and records an append-only actor/time/action event without changing submitted
records or the original evidence identity, path, hash and associations. Evidence
with recovery history cannot be deleted from drafts because its audit history
must remain intact. `EvidenceRecoveryTests` covers missing files, matching and
mismatched bytes, corruption, storage failures, repeated retries, permissions,
cross-station access and submitted immutability. `EvidenceRecoveryMigrationTests`
verifies the additive 0035 migration preserves submitted evidence and facts.
Storage/database crash atomicity and production storage guarantees remain in
Milestone 8; unreferenced objects may require reconciliation.

Evidence remediation verification: 191 tests ran (190 passed and one
PostgreSQL-specific test skipped). The fresh test database and representative
0034–0035 evidence-preservation migration passed; Django system checks,
migration consistency and tracked/untracked diff checks passed.
