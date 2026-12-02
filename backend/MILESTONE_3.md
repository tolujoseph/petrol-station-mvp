# Milestone 3: physical reconciliation and inventory

Physical results are separate from captured two-stage facts. The implementation
is in `daily_ops/services/physical.py`, `physical_models.py` and
`api/physical.py`; the API contract is in `API.md`. Migration 0030 adds one
append-only calculation snapshot table and makes no changes to historical
records. A current-result flag and invalidation metadata change when results
are superseded; snapshots and source records remain available in history.

## Requirements traceability and evidence

| Requirement | Implementation and test evidence |
| --- | --- |
| Official source, hierarchy, settings and provenance | Each calculation references the official operational revision and stores readings, opening provenance, mapping and dated settings IDs; `test_settings_effective_date_and_mapping_reference`, `test_multiple_nozzles_pumps_and_products_do_not_net`. |
| Nozzle, pump, tank and product reconciliation | Decimal arithmetic; signed group discrepancies and distinct shortage/excess totals, `test_raw_and_adjusted_are_independent_and_retry_is_idempotent`, `test_multiple_nozzles_pumps_and_products_do_not_net`. |
| Calibration tolerance and zero | Fractional rates and inclusive tolerance boundaries, `test_exact_tolerance_boundaries`, `test_missing_gap_negative_and_zero_are_distinct`. Zero sales-related stock yields an undefined observed percentage. |
| Returns, through-pump and stock-direct consumption | Return is not deducted from tank stock; consumption is deducted once from tank movement, through-pump consumption and return from pump movement; `test_multiple_deliveries_and_non_sales`. Movement records do not identify an individual pump; group calculations use the recorded tank and through-nozzle flag and do not invent per-pump allocations. Returns marked outside nozzles are unavailable. |
| Deliveries | Actual received stock contributes to tank movement; individual purchased-minus-received discrepancies use zero tolerance, `test_multiple_deliveries_and_non_sales`. |
| Invalid or incomplete inputs | Missing settings, openings, mappings, gaps, negative movements, excessive return/consumption and capacity exceedance produce explicit incomplete outcomes; `test_missing_settings_preserves_raw_result_and_incomplete_totals`, `test_missing_mapping_gap_invalid_consumption_and_unknown_tank`, `test_negative_tank_and_excess_return_are_unavailable`. |
| Inventory | Dated latest official stage or unsuperseded legacy tank closing; tank capacity, threshold and utilisation; product and station totals require a common date. `test_inventory_capacity_and_missing_station_totals`, `test_api_results_and_history`. |
| Isolation, retry, rollback and history | Station-scoped API, station lock and unique current result; historical correction invalidation occurs in submission transaction. `test_invalidation_rollback_and_station_isolation`, `test_invalidation_preserves_later_runs_and_other_station`, `test_failed_replacement_rolls_back_invalidation`, `test_failure_does_not_create_partial_result_or_erase_facts`. |
| Configuration recovery | Incomplete calculations are invalidated when missing product settings are added; available results prevent unsafe backdating. `test_missing_settings_can_be_added_then_recalculated`. |
| Migration and regression | `PhysicalMigrationTests` migrates representative legacy and stage facts across 0029–0030; the full Django test run creates a fresh database and exercises earlier migration and regression tests. |

Numerical example: opening stock 1000, closing 900 and no deliveries means tank
movement 100. A pump movement of 104.25 produces raw difference +4.25 litres,
outside the one-litre tolerance. At 4.25%, calibration is 4.25, expected sales
104.25 and adjusted shortage zero: the adjusted result balances while the raw
alert remains. Separate deliveries purchased 20/20 and received 18/22 have
individual shortages +2 and -2; neither discrepancy is erased by their sum.

Results use Python Decimal arithmetic at the configured default 28-digit
precision. Decimal strings preserve intermediate precision; no monetary or
volume rounding policy is invented. Calculations are explicit per-day requests;
there is no automatic full downstream recalculation. The financial engine,
notifications, production object storage, frontend integration and PostgreSQL
concurrency verification remain in their assigned later milestones. SQLite
results do not establish PostgreSQL locking guarantees.

The inventory API distinguishes stock completeness from movement completeness:
a saved official closing may be available when its physical calculation is not.
`test_inventory_uses_latest_unsuperseded_legacy_closing` covers the legacy
source; `test_physical_calculation_does_not_claim_financial_report_complete`
checks financial report completeness. `test_opposite_discrepancies_in_same_product_remain_separate`
checks opposing discrepancies within one product. Results for an unassignable
pump or missing tank group remain incomplete; no allocation is inferred.

Verification: the starting suite ran 134 tests (133 passed, one PostgreSQL-only
skip). The final suite ran 156 tests (155 passed, the same skip); the fresh test
database and representative 0029–0030 legacy migration passed. Django system
checks, `makemigrations --check --dry-run`, and `git diff --check` passed.
Physical results do not block independent price changes, as covered by
`test_physical_results_do_not_block_independent_price_changes`.

## Independent audit remediation

| Finding | Remediation | Regression evidence |
| --- | --- | --- |
| Incomplete inventory totals | Inventory propagates calculation-level and tank-level incompleteness through product/station movement totals; independently known closing stock and labelled subtotals remain available. | `test_unread_tank_delivery_invalidates_inventory_without_erasing_known_tank`, `test_combined_multiple_products_never_publish_partial_inventory_totals` |
| Delivery trading date | Each delivery retains its actual date and evidence. A date mismatch is identified individually, excluded from known date-matched delivery subtotals, and makes the affected tank and aggregates unavailable until a reasoned stage correction. Submission time is independent of delivery date. | `test_mixed_dates_preserve_facts_and_known_subtotal`, `test_late_submission_and_audited_delivery_correction_preserve_facts_evidence` |
| Historical capacity | Equipment snapshots capture dated capacity; exact-day owner attestations supply missing historical provenance without inventing past values. Opening and closing exceeding a known historical capacity are flagged independently and prevent derived sales inputs. Unknown legacy provenance is explicit and incomplete. | `test_capacity_boundaries_opening_and_closing`, `test_historical_snapshot_survives_later_capacity_change_and_inherited_opening`, `test_unknown_capacity_requires_owner_attestation_and_preserves_history`, `test_attestation_failure_rolls_back_new_record_and_invalidation` |

Migration 0031 adds nullable snapshot capacity history and the append-only owner
attestation table. It does not infer capacities for existing snapshots. Existing
current physical calculations are invalidated and retained, since they predate
the delivery-date and capacity safeguards. `CapacityMigrationTests` verifies
preservation of legacy facts, delivery evidence and old result payloads during
0030–0031; the complete test suite also builds a fresh database.

Remediation verification: the final full suite ran 165 tests (164 passed and one
PostgreSQL-specific skip). Fresh test database creation and the representative
0030–0031 migration test passed. Django system checks, migration consistency
and tracked/untracked diff whitespace checks passed. Production PostgreSQL
locking remains assigned to Milestone 8.

## Strict capacity provenance

A capacity snapshot entry is usable only when it is a finite, positive
Decimal fitting the tank capacity field's precision. Absent snapshots or keys,
null values and malformed values all remain unknown. They make affected sales
and aggregates incomplete; a station owner may provide an exact-date audited
attestation using the API documented in `API.md`. The calculation does not use
mutable current tank capacity as a historical fallback. Captured readings,
deliveries and evidence remain available.

Regression evidence: `test_absent_null_and_invalid_capacities_are_unknown`,
`test_null_capacity_preserves_facts_then_owner_attests`,
`test_null_capacity_and_unattributed_delivery_combined_failure` and
`test_null_capacity_submission_requires_owner_attestation`. The 0031–0032
migration test verifies existing current results are invalidated without
changing their payloads, source readings or unknown capacity snapshots. Migration
0032 deliberately invalidates all current physical results because earlier
versions could have represented missing capacity as known; users may recalculate
once applicable capacity provenance is established.

Strict-capacity verification: 170 tests ran (169 passed and one
PostgreSQL-specific test skipped). Django system checks, migration consistency
and tracked/untracked diff whitespace checks passed; the suite exercised fresh
database creation and the 0031–0032 preservation migration.

## Cumulative audit remediation

| Finding | Protection and evidence |
| --- | --- |
| Zero capacity | Tank API/model, owner attestations and physical resolution require strictly positive finite capacities. Database constraints prevent new zero values; legacy zero tank and attestation values are retained with an explicit invalid marker and never used for calculations. `test_zero_capacity_rejected_in_equipment_attestation_and_snapshot`, `test_combined_invalid_capacity_and_unknown_threshold_remain_separate`. |
| Admin isolation | Every registered admin model was reviewed. Non-superuser staff have station-scoped view-only access; related list filters and bulk actions are disabled. User/station mutation and global group administration require superuser authority. `AdminStationIsolationTests` exercises actual staff accounts, foreign URLs, role escalation, password and group paths, bulk actions and platform superusers. |
| Historical threshold | Dated equipment snapshots and exact-day owner attestations supply threshold and source. Missing historical thresholds leave low-stock assessments unavailable without suppressing valid sales calculations. Tests: `test_historical_threshold_survives_current_change_and_zero_stock`, `test_missing_threshold_has_no_alert_but_valid_physical_totals`, `test_threshold_attestations_are_audited_scoped_and_invalidate`. |

Migrations 0033–0034 add threshold provenance and audited resolution, retain
legacy invalid zero values and source records, and invalidate old current
physical results while preserving their payloads. Existing snapshots do not
receive fabricated historical thresholds. The representative 0032–0034
migration regression checks readings, delivery evidence, legacy zero tank and
attestation values, snapshots and prior calculation payloads.

Cumulative remediation verification: 180 tests ran (179 passed and one
PostgreSQL-specific test skipped). Django system checks, migration consistency
and tracked/untracked diff checks passed. The suite exercised both fresh database
creation and the representative 0032–0034 legacy preservation migration.

Final cumulative verification: 181 tests ran (180 passed and one
PostgreSQL-specific test skipped). Fresh test database creation, representative
0032–0034 migration preservation, Django system checks, migration consistency
and tracked/untracked diff checks passed.
