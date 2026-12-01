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

### GET `/daily-entries/`

**Purpose:** Managers list their own resumable drafts. Owners list their station's captured drafts and submissions with calculation status.

**Access:** Authenticated Manager assigned to a station.

### POST `/daily-entries/`

**Purpose:** Create a draft containing a station's daily readings and financial transactions. Drafts can later be retrieved and updated. After any evidence upload, call `POST /daily-entries/{entry_id}/finalise/` to record the submission and attempt calculation. Mandatory photographs belong to the replacement Milestone 2 workflow.

**Access:** Authenticated Manager assigned to a station.

#### Request body

```json
{
  "entry_date": "2026-10-09",
  "pump_readings": [
    {
      "pump": 1,
      "closing_reading": "1100.00"
    }
  ],
  "tank_readings": [
    {
      "tank": 1,
      "closing_reading": "4900.00"
    }
  ],
  "financial_transactions": [
    {
      "product_type": "PMS",
      "transaction_type": "POS",
      "amount": "150.00",
      "description": "POS sales"
    },
    {
      "product_type": "PMS",
      "transaction_type": "cash_bank",
      "amount": "6.00",
      "description": "Cash sales"
    },
    {
      "product_type": "PMS",
      "transaction_type": "expense",
      "amount": "5.00",
      "description": "Station expenses"
    }
  ]
}
```

The IDs shown for the pump and tank are examples; use IDs returned by your backend for the authenticated user's station.

#### Draft lifecycle endpoints

- `GET /daily-entries/{entry_id}/`: retrieve captured station facts, calculation status, readings, transaction rows, notes and evidence IDs/URLs. Managers see their own entries; owners see all entries of their station.
- `PATCH /daily-entries/{entry_id}/`: update a draft. Existing reading records are updated in place for equipment that remains selected, preserving its uploaded evidence. Removing equipment removes its reading and evidence.
- `DELETE /daily-entries/{entry_id}/`: permanently discard a draft and associated records. The frontend must require explicit confirmation before calling this endpoint.

Only the creating manager can update or discard a draft. Owners can read station entries and evidence, including drafts. Cross-station entries are not exposed. Submitted entries cannot be edited or deleted through the draft endpoint.

#### Transaction types

- `POS`
- `cash_bank`
- `CREDIT`
- `expense`
- `transfer`
- `shell_deposit`

Supported product types are `PMS` and `AGO`.

#### Successful response

HTTP `201 Created`

The response contains the new draft ID, status, date, notes and reading IDs. Reconciliation results are created only after finalisation.

### POST `/daily-entries/{entry_id}/finalise/`

**Purpose:** Preserve submitted facts and attempt reconciliation. A calculation failure does not undo the submission.

**Access:** The manager who created the draft, assigned to the same station.

The response includes `submitted`, `calculation_status` and `calculation_reason`. On calculation failure it remains submitted with status `unavailable`; no partial result is retained. The owner may use `POST /daily-entries/{id}/retry-calculation/` after dependencies are resolved. Legacy evidence remains optional until Milestone 2.

A saved daily result contains fields such as:

- `station`
- `entry_date`
- `pump_volume`
- `tank_movement`
- `physical_difference`
- `physical_within_tolerance` (nullable for results calculated before this field was introduced)
- `expected_revenue`
- `actual_sales`
- `financial_difference`
- `fuel_cost`
- `gross_profit`
- `expenses`
- `net_profit`
- `calculated_at`

The `station` and `manager` are derived from the authenticated user, not from the request body.

#### Validation and errors

- `400 Bad Request`: Invalid fields, negative amounts, duplicate readings, readings for another station, invalid settings, or a duplicate effective date.
- `403 Forbidden`: The user lacks the required Manager role or station assignment.
- `401 Unauthorized`: The request is not authenticated.
- `500 Internal Server Error`: An unexpected calculation failure prevents the submission from completing.

Failed submissions should not leave partial daily-entry records behind.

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
- The latest successfully submitted entry for a station/date is the official entry for reporting and for future reading baselines. A newer draft does not replace it; a later successful submission for the same date becomes the official version while earlier records remain stored.
- The frontend should display validation errors returned by the API rather than assuming every request succeeds.
- The current API uses session-based authentication; cross-origin frontend integration may require appropriate CSRF and CORS configuration.

## 6. Current scope

This document covers the legacy daily submission and reporting APIs. Equipment, opening readings, independent prices and product-specific settings are documented in MILESTONE_1.md; their integration with the new submission and reconciliation workflows remains outstanding.