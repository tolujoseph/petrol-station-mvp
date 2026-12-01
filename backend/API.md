# Legacy API documentation

For the authoritative Milestone 1 API contract, transition status and limitations, see [MILESTONE_1.md](MILESTONE_1.md). The legacy reconciliation behavior described below has not yet been upgraded to the confirmed business rules.

# Petrol Station Backend API

## 1. Overview

This API supports daily petrol station operations, including:

- Recording pump meter readings and tank readings.
- Recording POS, cash/bank, credit sales and expenses.
- Calculating fuel movement, expected revenue and profit.
- Retrieving daily reconciliation results.
- Retrieving discrepancy reports.

**Base URL (local development):** `http://127.0.0.1:8000/api/`

## 2. Authentication and authorisation

The API requires authentication.

Authentication currently uses Django REST Framework's `SessionAuthentication`. Users must be logged in and should send their session cookie with requests.

| Role | Permissions |
|---|---|
| Manager | Submit daily entries and read station settings |
| Owner | Read reports and station settings; create new effective-dated settings |
| Authenticated user | View daily results for their assigned station |

Users cannot submit readings for pumps or tanks belonging to another station.

A user without an assigned station cannot use the protected Manager or Owner endpoints.

## 3. Endpoints

### GET `/station/settings/products/`

**Purpose:** Retrieve the effective combined price timeline resolved from both legacy and independent records. Use `?history=raw` to inspect unchanged legacy records; see MILESTONE_1.md for invalid-value handling.

**Access:** Authenticated Manager or Owner assigned to a station.

### POST `/station/settings/products/`

**Purpose:** Add a new effective-dated product settings version. Existing versions are not edited in place.

**Access:** Owner assigned to a station.

Example request:

```json
{
  "product_type": "PMS",
  "selling_price": "1.50",
  "landing_cost": "1.20",
  "effective_from": "2026-11-01"
}
```

### GET `/station/settings/reconciliation/`

**Purpose:** Retrieve all effective-dated reconciliation settings for the authenticated user's station.

**Access:** Authenticated Manager or Owner assigned to a station.

### POST `/station/settings/reconciliation/`

**Purpose:** Add a new effective-dated reconciliation settings version.

**Access:** Owner assigned to a station.

Example request:

```json
{
  "adjustment_divisor": "20",
  "adjustment_factor": "0.85",
  "physical_tolerance": "5.00",
  "adjustment_tolerance": "0.05",
  "effective_from": "2026-11-01"
}
```

`physical_tolerance` controls physical pump-versus-tank reconciliation. `adjustment_tolerance` is stored separately; its legacy validation semantics are not applied by the old calculation; the confirmed product-specific rules are documented in MILESTONE_1.md. The API does not allow editing or deleting an existing settings version.

### Legacy daily records: read-only

`GET /daily-entries/`, `GET /daily-entries/{id}/`, and
`GET /evidence/{pump|tank}/{id}/image/` retain station-scoped historical
access. Managers can read their own legacy records; owners can review their
station's captured records and evidence.

Legacy `POST /daily-entries/`, `PATCH` and `DELETE /daily-entries/{id}/`,
`POST /daily-entries/{id}/finalise/`, `POST /daily-entries/{id}/retry-calculation/`,
and legacy pump/tank evidence uploads return HTTP 410 with an instruction to
use the two-stage submission endpoints. Existing records and files are not
modified. This is a breaking write-contract change; see the Milestone 2 section.

### GET `/reports/daily-results/` and `/reports/discrepancies/`

Both station-scoped endpoints return an object with `results` and `completeness`. This is a **breaking change** from the previous ungrouped JSON array. The existing frontend History view expects an array and must be updated by the frontend developer before these APIs are used in the UI; until then it can incorrectly display “No submitted entries.” No frontend files were changed here.

Example for `/reports/daily-results/?start_date=2026-02-01&end_date=2026-02-03&group_by=month` (figures abbreviated):

```json
{
  "group_by": "month",
  "results": [{
    "period": "2026-02", "entry_count": 1, "pump_volume": "10.00",
    "completeness": {"submitted_trading_days": 2, "available_calculation_days": 1,
      "unavailable_calculation_days": 1,
      "unavailable_calculations": [{"entry_id": 1, "date": "2026-02-01", "status": "unavailable", "reason": "No opening reading"}],
      "calendar_dates_without_submissions_count": 1,
      "calendar_dates_without_submissions": ["2026-02-03"], "missing_dates_truncated": false,
      "missing_submission_scope": "calendar_dates_not_confirmed_trading_days", "totals_complete": false}
  }],
  "completeness": {"submitted_trading_days": 2, "available_calculation_days": 1,
    "unavailable_calculation_days": 1,
    "unavailable_calculations": [{"entry_id": 1, "date": "2026-02-01", "status": "unavailable", "reason": "No opening reading"}],
    "calendar_dates_without_submissions_count": 1, "calendar_dates_without_submissions": ["2026-02-03"],
    "missing_dates_truncated": false, "missing_submission_scope": "calendar_dates_not_confirmed_trading_days", "totals_complete": false}
}
```

`results` includes available official calculations only. Aggregates are explicitly partial when their completeness is false; grouped periods with submissions but no available calculations have `entry_count: 0` and null metrics, not zero. `group_by=day|month|year` adds per-period completeness. The discrepancy endpoint uses the same completeness assessment before filtering to nonzero discrepancies: an empty result list is not proof of a clean station when calculations are unavailable.

For an explicit `date`, or a range containing both `start_date` and `end_date`, calendar dates without submissions are counted separately from submitted dates with unavailable/pending calculations. The station trading calendar is not confirmed, so an absent calendar date does not itself prove that a required trading-day submission was missed. At most 366 missing dates are listed; the total count remains accurate and `missing_dates_truncated` signals truncation. For an open-ended or omitted range, missing-date count and list are null and `missing_submission_scope` is `unknown_unbounded_range`. `totals_complete` is false when any unavailable calculation or absent bounded calendar date exists, true only for a bounded range with neither, and null when missing dates cannot be assessed and no known incomplete calculation exists.

Historical submissions can invalidate later calculations. Their original `DailyResult` rows remain stored; `GET /daily-entries/{id}/` exposes them under `calculation_record`, with `is_current: false` and the invalidation reason. The records are excluded from reports until the later recalculation workflow is implemented. Migration 0022 conservatively marks existing results unavailable when an earlier-dated submission was made after their calculation timestamp.

## 4. Business rules

### Pump volume

Pump volume is calculated from the current closing meter reading minus the previous closing meter reading for that pump. Only the latest successfully submitted entry for an earlier station date can provide the previous reading; drafts and superseded submissions are ignored. If there is no earlier official reading, the submitted first closing reading becomes the next day’s baseline and its own movement is unavailable, not zero.

### Tank movement

Tank movement is calculated using the previous tank closing reading, recorded deliveries and the current closing reading.

### Expected revenue

Adjustment = (tank movement / adjustment divisor) × adjustment factor. Expected sales volume = tank movement + adjustment. Expected revenue = expected sales volume × applicable selling price. This adjustment affects expected sales volume and revenue only; it never changes raw pump readings or tank movement. The spreadsheet-derived divisor (20) and factor (0.85) are preserved as settings. The legacy adjustment tolerance is not applied by this calculation. The confirmed product-specific tolerance uses a decimal fraction of 0.0005 and will be integrated in the upgraded reconciliation engine.

### Actual sales

Actual sales include POS, cash/bank and credit transactions. Expenses are excluded.

### Profit

- Fuel cost = tank movement × applicable landing cost.
- Gross profit = expected revenue − fuel cost.
- Net profit = gross profit − expenses.

### Historical settings

Product pricing, landing costs and reconciliation settings are selected according to their effective dates.

## 5. Important integration notes

- Send dates in `YYYY-MM-DD` format.
- Send monetary amounts and meter readings as decimal strings.
- Do not send the station ID or manager ID when submitting a daily entry.
- Use the actual pump and tank IDs supplied by the backend.
- The latest submitted revision of each stage is official. Drafts never replace submitted revisions. Legacy facts remain separately accessible and their unreplaced stage is referenced by `legacy_source`.
- The frontend should display validation errors returned by the API rather than assuming every request succeeds.
- The current API uses session-based authentication; cross-origin frontend integration may require appropriate CSRF and CORS configuration.

## 6. Current scope

Legacy records are read-only. Equipment, openings, prices and settings are documented in MILESTONE_1.md. The two-stage collection contract follows; full reconciliation belongs to later milestones.
## Milestone 2 stage collection

The new endpoints are station-scoped and require an authenticated manager or
owner assigned to that station. Either role can create its own draft and submit
it; owners can independently inspect all station revisions and evidence. A draft
is editable only by its creator. All dates are ISO trading dates. Both deadlines
are 12:00 Africa/Lagos on the day after the trading date, regardless of the UTC
calendar date. Submissions after that instant are accepted and returned as late.

* `GET /api/trading-days/2026-02-01/` returns the deadline and independent stage
  states (`missing`, `draft`, `submitted`, `incomplete`), `overdue`, official and draft IDs.
  A missing-day response before its deadline is, for example:

```json
{"id":null,"trading_date":"2026-02-01","deadline":"2026-02-02T12:00:00+01:00","stages":{"operational":{"state":"missing","overdue":false,"official_revision":null,"draft_revision":null,"legacy_source":null},"financial":{"state":"missing","overdue":false,"official_revision":null,"draft_revision":null,"legacy_source":null}},"legacy_entries_exist":false,"legacy_entry":null}
```

* `POST /api/trading-days/2026-02-01/operational/draft/` creates a draft; use
  `financial` for the other stage. To correct an official stage use
  `{"expected_official_revision":42,"reason":"corrected reading"}`. The
  previous revision must still be official. Repeating the identical request by
  the creator returns the existing draft; changed correction parameters fail.
* `PATCH /api/stage-revisions/42/` updates a draft. Include its current
  `expected_version`; stale edits return 400. Supplied lists replace that fact
  list, and omitted lists remain unchanged. For example:

```json
{"expected_version":1,"notes":"evening","readings":[{"nozzle":12,"closing":"105.00"},{"tank":7,"closing":"900.00"}],"deliveries":[{"tank":7,"delivery_date":"2026-02-01","purchased":"100.00","received":"98.00","supplier":"Supplier","reference":"DN-1"}],"movements":[{"tank":7,"kind":"return","quantity":"2.00","through_nozzle":true}]}
```

  Readings with evidence and deliveries with attached evidence cannot be
  removed by a draft edit. Include the existing `id` in delivery or financial
  facts to edit them in place and preserve linked evidence; facts with evidence
  cannot be removed. Closing readings are nonnegative, but
  a closing below its opening and a received quantity above or below purchased
  are preserved. Movement kinds are `return`, `calibration`, `vehicle`,
  `generator`, and `other`.
* A financial patch uses `financial_facts` instead of operational lists:

```json
{"expected_version":1,"financial_facts":[{"classification":"gross_cash_sales","amount":"3000.00","product_type":"PMS"},{"classification":"actual_remaining_cash","amount":"2500.00"},{"classification":"pos_sales","amount":"400.00","reference":"POS 1"},{"classification":"sales_transfer","amount":"100.00"},{"classification":"expense","amount":"500.00","description":"repairs","recipient":"Vendor","payment_method":"cash","fact_date":"2026-02-01"},{"classification":"internal_transfer","amount":"1000.00"}]}
```

  Other supported classifications are `credit_sales`, `deposit`, `repayment`,
  `imprest`, `owner_drawing` and `other`. They are stored facts; no sales,
  expense, banking or profit calculation is performed. A financial submission
  requires gross-cash and independently entered remaining-cash facts; zero is
  valid and multiple product-attributed facts are supported. Multiple other facts are supported.
* `POST /api/stage-revisions/42/evidence/` uses multipart fields `image`,
  `idempotency_key` (UUID), and at most one of `reading`, `delivery`, or `financial_fact`. Reading evidence
  must be a valid image; delivery evidence may be a document. Omit both for
  general stage evidence; financial-stage attachments may be documents. The
  same key, bytes and target replay the saved ID while the draft is editable; a reused key with different bytes or target is rejected. Files are stored
  before the database row and cleaned up on ordinary database failure. A storage
  backend failure or process crash can still leave an orphaned file: storage
  reconciliation and private production object storage belong to Milestone 8.
* `POST /api/stage-revisions/42/submit/` takes `{"expected_version":2}`.
  Missing known required readings or photographs returns 400 and preserves the
  draft. Repeating a successful submission by its actor returns the same
  submission. Successful submissions remain immutable; a correction is a new
  revision with its own facts and evidence. No owner approval is required.
* `GET /api/stage-revisions/42/`,
  `GET /api/trading-days/2026-02-01/operational/official/`, and
  `GET /api/trading-days/2026-02-01/operational/history/` provide raw facts,
  official facts and revision history. Use `financial` for the other stage.
  `GET /api/stage-evidence/5/` streams authorized evidence as an attachment.
  `DELETE /api/stage-evidence/5/` explicitly removes evidence only from a
  draft owned by the requester; submitted evidence cannot be deleted.
  Cross-station access returns 404.

Readings expose `opening`, `opening_source` (previous stage reading ID),
`legacy_tank_reading`, `verified_opening`, `opening_gap`, `opening_is_current`
and the historical pump-to-tank `mapping`. Null opening means missing, not
zero. An intervening missing calendar date sets `opening_gap`; a historical
correction retains the original inherited opening but sets
`opening_is_current` false. Initial openings are accepted only from the owner's
verified records. Legacy pump-level readings are never converted into nozzle
readings. The calculation status is `unavailable` because the new reconciliation
engines are deferred, and stage facts remain retrievable.

Equipment activation history did not exist in legacy data. Dated snapshots are
recorded on equipment changes and, where absent, on first submission for the
current Lagos date. When no snapshot applies to a historical date, submission returns 400 and the
draft and evidence remain intact. The owner must attest the actual applicable
equipment for that specific date using the endpoint below; the attestation is
not extrapolated to other dates. Empty lists mean the owner verified no such
equipment existed. Known equipment requires one reading and accessible photograph
for each item.

The official legacy reports now count a date with any submitted stage once and
mark its calculation unavailable, superseding any legacy total on that date.
Their completeness metadata therefore remains authoritative; stage calculations
are never silently added as zero. Legacy combined records remain independently
retrievable. All legacy submission writes are disabled. These additions require
frontend adaptation; the existing report-envelope change remains documented above.

**Historical equipment attestation:** an owner posts to
`/api/trading-days/2026-02-01/equipment-resolution/`:

```json
{"nozzle_ids":[12],"tank_ids":[7],"reason":"Verified against the dated equipment register"}
```

The date must be in the past and IDs must belong to the station. A correction
before operational submission must include `expected_revision` equal to the
latest attestation ID; earlier attestations remain available through GET at the
same URL. A submitted operational stage locks the attestation for that date.
The stage exposes `equipment_resolution` and the audit actor, time, reason and
superseded record are available in the attestation history. No historical
configuration is automatically created.

**Legacy lineage:** for the first stage on a date with a submitted legacy entry,
include `{"legacy_entry":123,"reason":"Correct historical financial facts"}`
in draft creation. Each replacement stage separately references that legacy
record. `GET /trading-days/{date}/` exposes `legacy_entry` and a `legacy_source`
for an unreplaced stage, allowing its original facts and evidence to remain
retrievable. A subsequent correction uses `expected_official_revision` and a
reason. For older stages created before lineage existed, the API exposes
`legacy_lineage_unresolved`; a new correction must explicitly supply the legacy
ID and reason, without changing the original stage.

**Draft handover:** an owner posts to `/api/stage-revisions/42/handover/`:

```json
{"manager":17,"reason":"Covering an absent manager","expected_version":2,"idempotency_key":"fd7ea5d4-3188-4ba3-8e4a-00d27894aacd"}
```

The target must be an active manager in the same station. Handover preserves
all draft facts and evidence, records actor, previous and new manager, reason
and time, and increments the version. Stale writes and the previous manager's
edits are rejected. A retry with the same key and payload returns the same
handover; changing its actor, target or reason returns 400. History appears in
the stage detail. No submitted revision can be handed over.

For a two-stage date, an unavailable calculation entry in report completeness
contains `stage_revisions`, mapping each submitted stage to its latest revision ID; a revision flagged for review is not official. This allows the owner to retrieve the underlying facts directly.

Pre-existing operational revisions submitted before equipment applicability was
verified and stages that predate an explicit legacy link are exposed as
`incomplete` with an `incomplete_revision` ID. They
remain retrievable in history and included as unavailable in report completeness,
but cannot supply official readings. The owner attests the historical equipment
and a manager creates a correction referencing that revision and a reason.
