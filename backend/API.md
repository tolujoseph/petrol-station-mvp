# Legacy API documentation

For the authoritative Milestone 1 API contract, transition status and limitations, see [MILESTONE_1.md](MILESTONE_1.md). The legacy reconciliation behavior described below has not yet been upgraded to the confirmed business rules.

# Petrol Station Backend API

Start browser integration with [FRONTEND_INTEGRATION.md](FRONTEND_INTEGRATION.md).
The [OpenAPI schema](openapi.yaml) covers browser bootstrap and trading-day status.

Business-date inputs use `YYYY-MM-DD`, from `0002-01-01` through
`9998-12-31` inclusive. Accounting month inputs use `YYYY-MM` within the
same years. Invalid and out-of-range values return structured HTTP 400
errors. A derived banking deadline may extend into January 9999.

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
  a draft may hold a closing below its opening (submission refuses it for a nozzle), and a
  received quantity above or below purchased is preserved. Movement kinds are `return`, `calibration`, `vehicle`,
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
  `idempotency_key` (UUID), and at most one of `reading`, `delivery`, or
  `financial_fact`. A reading upload also requires `reading_revision` from the
  reading's `closing_revision` in the draft API. The server saves the exact closing
  value with the photograph. An outdated revision returns 409. Changing the closing
  value leaves earlier photos in `evidence` and excludes them from `current_evidence`.
  The latest retake for the current closing revision is the required photo. The
  submission audit records any missing, corrupt, or unavailable earlier photo,
  including its original metadata, without requiring its recovery. The response
  exposes the observation as `storage_issue_at_submission` on the original record.
  Previously uploaded photos with unknown closing bindings remain visible in history.
  An editable draft needs a current photo for every required reading to submit.
  Reading evidence must be a valid image. Delivery and financial-stage attachments
  may be documents. Omit all targets for general stage evidence. The same key,
  bytes and binding replay the saved ID. A current reading upload can be replayed
  by its submitter after submission. A reused key with different details is rejected. Files are stored
  before the database row and cleaned up on ordinary database failure. A storage
  backend failure or process crash can still leave an orphaned file: storage
  reconciliation and private production object storage belong to Milestone 8.
* `GET /api/trading-days/YYYY-MM-DD/reading-setup/` returns the equipment IDs and
  opening readings applicable to the selected station and date. An absent opening
  is null. The `gap` flag indicates a closing reading from before the previous
  trading day. When historical equipment is unconfirmed, the current register is
  provided for reference. The preview writes no readings. Submission resolves and
  records the applicable openings under the station lock.
* Draft PATCH also accepts `confirmed_none`, a list of categories the manager says
  did not happen: `deliveries` for operational; `pos_sales`, `sales_transfer`,
  `credit_sales`, `repayment` and `expense` for financial. It replaces the saved
  list. A financial fact accepts `product_unknown: true`, meaning the manager was
  asked and does not know the fuel. Setting either `product_type` or
  `product_unknown` replaces the other. A key from the wrong stage, an unknown key,
  a category with both rows and a `confirmed_none` entry, or a fact with both
  answers returns 400. Drafts can otherwise be saved with answers missing. Both
  values are returned and copied into correction drafts.
* `POST /api/stage-revisions/42/submit/` takes `{"expected_version":2}`.
  Each `gross_cash_sales`, `pos_sales`, `sales_transfer` and `credit_sales` fact
  needs a fuel or `product_unknown`; each `expense` needs a `payment_method`, where
  `unknown` means Not sure. Each `credit_sales` fact also needs a customer (a named field
  or `recipient`) and each `expense` a named field, `description` or `recipient`. Movements
  of kind `return` or `other` need a `description`. A row of exactly 0 needs none of these. `deliveries` (operational) and `pos_sales`,
  `sales_transfer`, `credit_sales` and `expense` (financial) each need a row or a
  `confirmed_none` entry. A zero row is an answer. Otherwise the response is 400
  and the draft stays saved:

  ```json
  {"detail": "Some answers are missing.",
   "missing_answers": [{"code": "product", "category": "pos_sales", "fact": 12,
                        "message": "Choose the fuel for POS sales, or choose Not sure."}]}
  ```

  `code` is `product`, `payment_method`, `customer`, `description`, `movement_reason`,
  `return_nozzle`, `delivery_date`, `movement_exceeds_meter`, `deliveries` or `category`; `fact` is null when the answer concerns a whole category
  or a movement. `movement_reason` has category `movements` and adds `movement`, the row ID.
  So do `return_nozzle`, a return not through a nozzle, and `movement_exceeds_meter`,
  returns and metered use above what the tank's nozzles pumped, which also adds `tank` and
  names the largest movement. `delivery_date` (category `deliveries`) adds `delivery`, a row
  not dated on the trading date. Own use above the tank's depletion is accepted, because the
  tank reading may be the mistake, and is shown to the owner. A delivery or movement for a
  tank not in use that day is accepted and shown to the owner in `attention`. `movement_exceeds_meter` names the
  tank to use when a pump now draws from another one, and is skipped while a pump of that
  fuel has no tank mapping. Missing cash sales or counted cash
  keep their existing `financial_facts` error. A correction of an older record
  must be answered too. Publishing a proposal does not ask again, because a
  proposal cannot be edited; its gaps appear in `incomplete`.
  A nozzle closing below its opening is refused with 400, for first records,
  corrections, proposals and their publication, unless its reading was saved with
  `lower_confirmed: true` (the pump really shows it). A new closing clears that flag, no
  sales are proved from the reading, and the owner gets a `meter_lower` finding:

  ```json
  {"detail": "Pump 1, nozzle A: the closing meter reading 499.00 is lower than the opening reading 500.00. Check the reading. If it is what the meter shows, say that it is right and send again.",
   "meters_below_opening": [{"reading": 7, "nozzle": 12, "pump": 3, "opening": "500.00", "closing": "499.00", "message": "Pump 1, nozzle A: ..."}]}
  ```

  A tank that rises without a delivery is not refused; it appears in `attention`.
  Missing known required readings or photographs returns 400 and preserves the
  draft. Repeating a successful submission by its actor returns the same
  submission. Successful submissions remain immutable; a correction is a new
  revision with its own facts and evidence. No owner approval is required.

  The record is committed first and then calculated, physical before financial.
  The response, and that of `publish-proposal/`, adds:

  ```json
  {"processing": {"physical": {"status": "available", "id": 8, "reasons": []},
                  "financial": {"status": "partial", "id": 9, "reasons": ["Expense payment method is missing or unrecognised; cash reconciliation is unavailable."]},
                  "following": {"calculated": ["2026-02-02"], "pending": []}}}
  ```

  `status` is a calculation status or `failed`, `unavailable`, `pending` or
  `blocked_closed_period`; `id` is null when nothing was calculated. `following`
  lists later dates whose results depended on this one: up to 14 outstanding dates are
  calculated in date order and the rest stay pending. `processing` is null for
  a correction that is only proposed. A calculation failure never undoes the
  submission. Repeating a submission calculates only what is still outstanding for that
  date and the later ones, so it continues past the 14-date limit. A date that fails
  does not use up the limit and is tried after healthy ones, least recently tried first.
* `GET /api/stage-revisions/42/`,
  `GET /api/trading-days/2026-02-01/operational/official/`, and
  `GET /api/trading-days/2026-02-01/operational/history/` provide raw facts,
  official facts and revision history. Use `financial` for the other stage.
  `GET /api/stage-evidence/5/` streams authorized evidence as an attachment.
  `DELETE /api/stage-evidence/5/` explicitly removes evidence only from a
  draft owned by the requester; submitted evidence and evidence with recovery
  history cannot be deleted.
  Cross-station access returns 404.

Readings expose `opening`, `opening_source` (previous stage reading ID),
`legacy_tank_reading`, `verified_opening`, `opening_gap`, `opening_is_current`
and the historical pump-to-tank `mapping`. Null opening means missing, not
zero. An intervening missing calendar date sets `opening_gap`; a historical
correction retains the original inherited opening but sets
`opening_is_current` false. Initial openings are accepted only from the owner's
verified records. Once a station has an operational cutover, neither a legacy reading
nor any record before the cutover supplies an opening, including when openings are
worked out again after a correction.

A previous official closing outranks an ordinary verified opening. For a replaced or
reset nozzle meter the owner posts to `/api/station/openings/` with the nozzle, the
`trading_date` of its first reading, the new meter's starting `reading`, a `reason` and
`meter_replaced: true`. That reading then opens the nozzle on that date, and later days
follow its closings. The flag is refused for tanks and without a reason. The row keeps
the owner, time and reason and is never edited; the latest row for the date applies. A
replacement dated on a day with no record opens the next recorded day. If several were
recorded since the last reading, submission is refused until one is dated on that day.
A replacement dated in the future is refused, and so is an ordinary opening that an
earlier closing or a replaced meter would outrank. An owner takes a replacement back with
`POST /api/station/openings/{id}/withdraw/` and a `reason`. Every version of the replacement
for that nozzle and date is marked with `withdrawn_at`, `withdrawn_by` and
`withdrawal_reason`, stays in `GET /api/station/openings/`, and no longer opens the nozzle,
so the previous closing and any later correction of it apply again. The answer is the row
with `recalculation` (`calculated`, `pending`). Repeating it changes nothing. An ordinary
opening cannot be withdrawn (400), nor can anything in a closed month. Litres pumped on the old meter that day
before the change are not measured and show as a tank difference. Legacy pump-level readings are never converted into nozzle
readings. `calculation_status` on a stage stays `unavailable`: a stage holds facts
only, and its results are read from the physical and financial routes below.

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

## Milestone 3: physical reconciliation and inventory

These session-authenticated routes are scoped to the caller's assigned station;
assigned managers and owners may read results and calculate one trading day.
No calculation request changes submitted facts. Existing financial reports
still identify stage financial calculations as unavailable until Milestone 4.

* `POST /api/trading-days/YYYY-MM-DD/physical/` calculates the latest reviewed,
  official operational submission. An identical retry returns 200 and the same
  result; a new calculation returns 201. No reviewed submission returns 400.
  Computation is separate from fact submission and runs under the station lock.
* `GET /api/trading-days/YYYY-MM-DD/physical/` returns the current result, or
  `{trading_date, status: "unavailable", totals_complete: false, reason}`.
  `?history=true` returns all calculation revisions including invalidated ones.
  Each result includes `id`, `revision`, actor/time, current/invalidation
  metadata, equipment snapshot or resolution, `status`, `totals_complete`,
  `reasons`, `station_totals`, and `nozzles`, `pumps`, `tank_groups`, `products`
  and individual `deliveries`. Volumes/rates are decimal strings, unavailable
  values are null. Product and station shortage/excess totals are separate.
  Nozzle entries name their source reading, opening provenance and mapping;
  tank groups name their reading, pump, delivery and movement IDs and the
  effective settings ID. The original submission API exposes evidence.
  `raw_difference` is `chargeable_pump_volume - sales_related_tank_volume`:
  negative is a shortage, positive an excess. Own use and returns drawn through a
  nozzle come off the pump side; all recorded own use comes off the tank side.
  `pump_movement` and `tank_movement` stay as the recorded movements. It is null
  when either side cannot be established, but not when only the calibration
  setting is missing. `raw_difference_basis` is `chargeable_minus_sales_related`.
  A result without that key compared `pump_movement` with `tank_movement`; its raw
  figures differ on tanks with own use or returns. Those days show
  `calculation_outdated` in `attention`, their raw totals are left out of period
  reports, and operators replace them as described in DEPLOYMENT.md.
  `chargeable_pump_volume` depends only on valid nozzle readings, so a doubtful tank
  reading or delivery does not remove it. When returns, own use or nozzles are in doubt, products
  give `chargeable_pump_volume_at_least`, sometimes beside the exact figure. When `raw_difference` is null, a tank gives
  `raw_shortage_at_least` and `raw_shortage_at_least_exceeds_tolerance`: the shortage left
  if every recorded use is believed, doubtful deliveries never arrived and no fuel was
  returned. "What each least figure assumes" below lists its limits. Tanks are never netted. `movements_exceeding_fuel` lists `{basis, claimed, moved}`
  where `basis` is `meter` or `tank`, `movements_on_unused_tanks` lists movements on tanks
  not in use, and `tank_movement_at_most` counts deliveries of every date.
  `deliveries_above_capacity` lists `{delivery, litres}`, each delivery has `product` and
  `tank_in_use`. `purchases_above_capacity` is the same for the quantity bought. A tank's
  `pumped_above_stock` is `{claimed, moved}` when its own nozzles passed all the fuel that
  tank can have held, calibration allowed for, or null; a product has it only for pumps with
  no tank mapping. `products[].reading_impossible` is true in either case. `raw_difference` is
  null when the opening, the closing or a delivery is above the tank's capacity.
  `payload_version` identifies the figures and checks a physical or financial result
  carries. A current result with another version, or none, is also `calculation_outdated`.
  `observed_calibration_rate` is `(chargeable pump / sales-related tank) - 1`;
  a zero denominator yields null and `percentage_reason`. Tolerances are
  inclusive, rates are fractions, and decimal results are not rounded before
  serialization. `status: incomplete` means some component cannot be safely
  calculated; consumers must not present null aggregate values as zero.
* `GET /api/station/inventory/` gives tank closing stock, its stage or legacy
  reading source, Lagos trading date, age and freshness, capacity, utilisation,
  threshold and indicators. `physical_result` supplies the matching current
  calculated tank breakdown if available. Product and station stock totals
  are provided only when all included active tanks have readings on the same
  date; otherwise `totals_complete` is false and totals are null.

Corrections invalidate current results on that date and later dates atomically;
old records remain accessible in history. The corrected date and up to 14 later
outstanding dates are then calculated automatically. Results carry `incomplete`; the
physical result lists `deliveries` when an older record has no answer for them.

Inventory includes `movement_totals_complete` separately from stock
`totals_complete`; opening stock, actual delivered, stock depletion and
non-sales consumption totals are null unless every included tank has an
available physical result on the common date. Capacity and threshold totals
are null if any applicable tank lacks that configuration.

### Physical audit remediation: delivery dates and historical capacity

A delivery's actual `delivery_date` must match the operational trading date for
its received quantity to enter that day's physical calculation. A stage may be
submitted late; its submission timestamp does not change the delivery date.
Dates that differ are retained with their evidence and individually expose
`attribution_valid: false` and an actionable reason. The affected tank's
`delivered`, `tank_movement` and sales inputs are null; the separate
`known_delivered_subtotal` includes only date-matched deliveries and is not a
complete total. Use the existing reasoned operational correction workflow to
correct the recorded fact: the original revision and evidence remain in history,
and the correction invalidates affected physical calculations.

Equipment snapshots created after this change record the configured tank
capacities effective on their snapshot date. Old snapshots are not backfilled
from current equipment values. Unknown historical capacity makes affected
physical calculations incomplete. A missing, null, malformed, zero, negative or non-finite snapshot capacity is
unavailable and requires an owner attestation before affected derived results
can be calculated.
The tank group includes `capacity`, `capacity_known`, `capacity_snapshot`,
`capacity_attestation`, `opening_capacity_exceeded` and
`closing_capacity_exceeded`. Excess opening or closing stock makes sales inputs
unavailable while preserving readings and independently valid pump facts.

`GET /api/station/equipment/tanks/{id}/capacity-attestations/` returns the
station-scoped history. An owner can `POST` an exact-date historical attestation,
for example `{"trading_date":"2026-02-01","capacity":"2000.00","reason":"Verified original tank records"}`.
For a correction include `expected_revision` equal to the latest attestation ID
for that tank and date. The owner, reason, timestamp and superseded revision are
recorded; stale requests are rejected. The attestation affects only the named
date and transactionally invalidates saved physical results from that date
onwards. Managers can read but cannot create attestations.

Inventory tank entries include `movement_totals_complete` and
`movement_incomplete_reasons`; product and station movement totals are null
when the underlying physical result is incomplete. Independently known closing
stock and the physical component remain visible. `historical_capacity` and
`historical_capacity_known` describe the capacity applicable to the reading;
the existing `capacity` and utilisation describe current equipment configuration.

### Cumulative audit safeguards

Tank capacity must be a strictly positive finite decimal; zero is valid for
fuel readings and thresholds, but not capacity. Existing zero-capacity records
are preserved and marked as legacy invalid; capacity attestation history exposes
`legacy_invalid_capacity` for those records. They cannot supply calculations,
and inventory reports `current_capacity_invalid` with unavailable capacity
and utilisation. Correcting a tank's capacity clears its legacy marker.

Equipment snapshots capture the configured low-stock threshold for their
effective date. The physical tank group exposes `low_stock_threshold`,
`threshold_snapshot`, `threshold_attestation`, `low_stock`, and
`low_stock_assessment_reason`. Missing or invalid historical threshold produces
null low-stock assessment without blocking otherwise valid physical results.
Inventory's `low_stock_threshold` and `low_stock` use the reading's dated
threshold; `current_low_stock_threshold` separately shows current equipment
configuration. Missing historical thresholds are never inferred from today's
settings.

`GET /api/station/equipment/tanks/{id}/threshold-attestations/` lists dated
station-scoped history. Owners can POST
`{"trading_date":"2026-02-01","threshold":"500.00","reason":"Verified original records"}`.
A same-date correction requires `expected_revision` of the latest attestation.
The actor, reason, timestamp and superseded revision are retained; stale writes
are rejected. The limit only drives the low-stock warning and is not an input to any
figure, so no result is invalidated. The current physical result is returned with the
latest attested limit for its date, and the low-stock alert is evaluated again.

For Django administration, non-superuser staff with model permissions can only
view their own station's registered operational records and users; related
filters and mutation actions are disabled. Group administration and station or
user mutations are restricted to superusers, who retain platform-level access.
Operational configuration remains read-only in admin and uses the audited APIs.

### Evidence integrity and recovery

An upload replay succeeds only when an accessible stored copy matches the
original SHA-256 and the key, actor, target and supplied bytes match. The same
integrity check applies to reading, delivery and financial evidence, authorised
downloads and all attached evidence during submission. Initial writes are also
verified before success. Missing evidence
returns HTTP 409; a stored or supplied hash mismatch returns 409 and is never
overwritten. Storage service failures return HTTP 503 and should be retried.

`POST /api/stage-evidence/{id}/recover/` accepts multipart `image` containing
the original bytes. A station owner can recover draft or submitted evidence;
the current draft owner can recover their own draft evidence. Other users and
cross-station requests receive 404. If all stored copies are missing or corrupt, a verified
matching copy is written to a new storage path and checked again before success.
The original evidence record, path, hash, associations and submission are not
changed. Recovery returns `{id, recovered: true, audit_id}`; a matching retry
when a verified copy already exists returns `recovered: false` and records the
verification. `GET /api/stage-evidence/{id}/recover/` lists station-scoped audit
events with actor, time and action. A missing or corrupt recovered copy can be recovered
again; existing audit history is retained.

Recovery uses a distinct path to avoid overwriting existing evidence. Storage
and database commits are not atomic: ordinary audit-write failures clean up the
new copy, but a crash or storage failure can leave an unreferenced object for
later storage reconciliation. Existing corrupted objects are not replaced.

### Milestone 4 financial reconciliation

`GET /api/trading-days/{date}/financial-reconciliation/` returns the current
snapshot or unavailable; `?history=true` returns retained versions. `POST` by a
station owner or manager calculates or idempotently returns the current result.
It consumes the official stages and current physical calculation, recording their
IDs, product settings and independent selling/landing price provenance. Partial
metrics and explicit reasons identify unavailable dependencies. Discrepancy signs
are positive for shortage. Product net profit is before unallocated shared
expenses; station net includes shared expenses once. Other classifications are
unresolved and block a complete net result. Cash-paid expenses alone reduce
expected remaining cash and expected deposit; deposit verification is deferred.
Spending more cash than was sold gives a negative `cash.expected_remaining_cash`,
and `cash.expected_bank_deposit` is then null, never a negative obligation.
`cash.other_cash_movements` lists recorded repayments, deposits, owner drawings and
imprest, which are not sales and are not in expected cash.

`incomplete` lists what the record leaves unknown as `{code, category, message,
amount, fact_ids}`, with `code` `product`, `payment_method`, `unresolved`, `category` or
`blank_line`. `unresolved` (category `other`) totals non-zero `other` facts and facts whose
classification is inconsistent; an `other` row of exactly 0 has no effect. A `blank_line` entry names an active field, in force for the trading
date and configured when the record was submitted, that has no effective fact while its
category is not in `confirmed_none`. It adds `field_version`, `field_name` and `added_later` (the field was added
after the record was started, so it was not left blank by the manager); `amount`
is null and `fact_ids` lists amounts in the category recorded without a line name.
It covers cash, POS, transfer and credit sales, expenses and counted cash. An
explicit 0 clears it. It raises no alert and never changes `status` or a figure.

When money is uncertain, exact figures that depend on it stay null and separate fields
give the shortage that remains if every uncertain amount is counted in the manager's
favour: `products[].pump_shortage_at_least` (with
`pump_shortage_at_least_exceeds_tolerance`), `station.pump_net_shortage_at_least` and
`cash.cash_shortage_at_least`. Uncertain amounts are sales with no fuel, facts with
unresolved lineage, `unresolved` facts and, for cash, expenses paid an unknown way.
Each is null when the exact figure is known, when a needed answer is missing or when no
shortage is certain. `products[].pump_revenue_at_least` is used where pump litres are in
doubt and may be lower than `pump_revenue`. `station.pump_net_shortage_before_uncertain` and `cash.cash_shortage_before_uncertain`
are set when nothing is certain but a shortage would appear without the uncertain amounts;
the matching `incomplete_answer` is then high. One fuel's excess never reduces another's. A repayment or other
cash movement with unresolved lineage is null in `cash.other_cash_movements`, not 0.

### What each least figure assumes

A least figure survives doubtful entries and records that contradict themselves. A wrong
reading or answer that looks possible cannot be detected, so each figure assumes:

* `raw_shortage_at_least`: the opening and closing tank readings, the nozzle readings, the
  tank mapping, and the deliveries and own use recorded are right. There is none when the
  opening, the closing or one delivery is above the tank's capacity; an unknown capacity
  cannot be checked. "Through a nozzle" is believed unless returns and metered use pass the
  meter; then all own use is also taken off the tank. Own use on a tank not in use counts
  against every tank of that fuel.
* `chargeable_pump_volume_at_least` and `pump_revenue_at_least`: the nozzle readings and
  selling price are right, and own use not marked as metered was not metered. That last
  answer is not believed when own use is more than left the tank. A tank whose nozzles
  passed all the fuel it can have held counts as 0; other tanks of the fuel still count.
* `pump_shortage_at_least` and `pump_net_shortage_at_least`: the same, and amounts recorded
  with a known kind and fuel are right.
* `cash_shortage_at_least`: recorded cash sales, counted cash and expenses with a known
  payment method are right. It leaves out repayments, deposits, drawings and imprest.

An exact figure that rests on an impossible meter reading is kept, because removing it
would let a typed reading hide a shortage. `products[].reading_impossible` and
`station.reading_impossible` mark it in the financial result, `reading_impossible_dates`
lists such days for each period in period reports, and the alert details carry the flag.

If any sale above zero has no known fuel, no product comparison is made; `station.sales_comparison_level` is
`station` instead of `product`, and `station.pump_net_discrepancy` compares all
recorded sales with all pump sales. `station.expected_net_discrepancy` and
`station.pump_net_discrepancy` net every fuel, so an excess can hide a shortage.
Show them only as net figures; `pump_shortages` and `pump_excesses` keep the
directions apart. The former netted `station.expected_shortage` and
`station.pump_shortage` keys are removed; retained older results still have them.

`price_changes_after_submission` lists each fuel whose applicable selling price
changed after the date's first official financial submission: `product`,
`old_price`, `new_price`, `changed_by`, `changed_by_name`, `changed_at`, `reason`,
`price_id`, every step in `changes`, and `at_old_price` and `at_new_price`, each
with `pump_revenue`, `pump_shortage` and `station_pump_net_discrepancy`. A price
first entered after submission has a null `old_price`. A price changed and then put
back is still listed.

Owners create financial fields with `POST /api/station/financial-fields/`
(`name`, `classification`, `effective_from`, optional `active`). Create an audited
version with `POST /api/station/financial-fields/{key}/`, providing
`expected_revision` and `reason`. Setting `active` false deactivates a field from
the effective trading date and setting it true restores it. Closed accounting
months restrict effective-date changes. The collection endpoint lists the latest
configuration edit for each field. Use `?history=true` or the key endpoint for
history and `?trading_date=YYYY-MM-DD` for the applicable version on a trading date.
When versions share an effective date, the latest edit for that date applies.
Older versions with an unknown effective date are shown in configuration history.
Use the station cutover procedure in RELEASE_READINESS.md before reopening manager entry.
New facts and explicit owner reclassifications use an active version applicable on
the draft's trading date. Existing draft and submitted facts keep their recorded
classification and version. Corrections copy that snapshot and require an explicit
reasoned owner edit to reclassify it. Managers cannot configure fields.

#### Financial coverage and classification safeguards

Financial responses include `coverage` and `known_product_subtotals`. Station
physical-dependent totals are null when dated equipment coverage or physical
reconciliation is incomplete, even when a product subtotal is known. The
station exposes expected and pump net discrepancies, separate shortage and
excess totals, and per-method anomaly indicators. An anomaly is true if any
product breaches tolerance; null means the assessment is incomplete and no
known breach establishes an anomaly. Product results remain independently
available where their inputs are valid.

Standard classifications remain available without a configured field, including
when only some fields are configured. A fact using `field_version` must select a
current active station field; its classification is set by that version.
Existing unconfigured facts remain readable and editable without changing their
classification. Configured facts retain their version and classification during
edits; they cannot be removed from a draft. Financial correction drafts copy all
facts from the previous submission with a `source_fact_id`; inherited evidence
IDs refer to the original, retained attachments. Copied facts cannot be silently
removed; explicit amount amendments are captured in the reasoned revision. An owner
may explicitly select the current active version of the same field in a
reasoned correction, including a corrected classification. Hidden or historical
versions cannot be used for new facts. Facts tied to a historical version remain
editable with that original identity and remain auditable after submission.

Older unfinished correction drafts restore each missing historical fact as a
separate record via
`POST /api/stage-revisions/{id}/restore-financial-lineage/` with
`expected_version` and the previous revision's `source_fact`. A shared
classification, amount or field version does not establish identity; existing
draft facts cannot be linked or reassigned to a historical source. The
restoration never moves evidence from another draft fact; inherited evidence
continues to point to its original source. Each restoration records the actor,
time, source, resulting fact and correction reason in
`financial_lineage_recoveries`. An identical restoration retry returns the same
recovery ID with `replayed: true`, including after submission. Only the current
draft owner can recover or replay it; stale owners and other stations are denied.
Submission checks all source links, configured classifications and inherited
evidence. No historical field versions or source links are invented by migration.

Migration 0041 marks pre-existing unlinked correction-draft facts as
`lineage_ambiguous`, because they may be either new transactions or historical
copies. Earlier manually linked facts are also marked ambiguous, and those links
are flagged `source_link_untrusted`; unsubmitted links are detached while their
audit records are retained. Untrusted links do not inherit evidence. A correction
can be submitted, but financial totals that could double-count ambiguous facts
remain partial and its revenue review has unknown impact. Earlier affected
current calculations are invalidated, with historical payloads retained. Review
responses retain previously recorded impact separately while showing the current
impact as unknown. Pending lists also show unresolved lineage even if an earlier
review was acknowledged. Acknowledgement alone does not resolve uncertainty.

Owners inspect the current submission, evidence references and resolution
history with `GET /api/trading-days/{date}/financial-ambiguity-resolutions/`.
The normal stage history and evidence endpoints retain access to prior revisions
and attachments. To resolve one or more ambiguous facts, owners POST to the same
endpoint with `expected_revision`, a UUID `idempotency_key`, a correction `reason`,
and `decisions`, each containing `fact_id`, `decision` (`independent`, `duplicate`,
or `superseded`) and a nonblank `reason`. Independent facts are counted; duplicate
and superseded facts are excluded from calculations without deletion or evidence
reassignment. The owner decision creates a new official correction and records
actor, time, original state, decisions and change from recorded inclusion.
The true pre-resolution impact can remain unknown. A repeated identical request
returns the same audit record; changed payloads or actors cannot reuse the key.
An unfinished financial draft must be completed before resolution. Recalculation
runs after the correction commits; if it fails, retry this request or the normal
financial calculation endpoint. A successful normal calculation attaches its
result to the matching resolution audit only when the frozen payload and source
references also match, in addition to the station and financial revision;
later calculations cannot replace that recorded impact. Later correction drafts
inherit the decision.

Each new resolution freezes its original financial impact and exact operational
and physical result references at submission. If its normal calculation fails
and a later correction becomes official, an owner can POST
`/api/station/financial-ambiguity-resolutions/{id}/recover-impact/`. Recovery
records the frozen impact as a historical, non-current calculation; it never
replaces the latest official result. Repeated requests return the same record.
The resolution's `impact_recovery` reports `complete`, `partial`, `pending` or
`unavailable`, with a reason when dependencies are incomplete or unavailable.
Older resolutions without retained inputs, or captures that failed, cannot be
safely reconstructed from mutable current settings; their impact remains
explicitly unavailable. Migration 0044 also marks previously attached results
without matching frozen provenance unavailable; it preserves their associations
and payloads but does not expose them as verified impacts. Migration 0045 also
checks the validity of matching source references and frozen facts. A missing
physical dependency can support a partial impact only when the snapshot records
the missing dependency; it cannot support a complete impact. This endpoint does not provide general historical
recalculation; see `POST /api/station/recalculate/`.

Normal financial submissions and owner-resolution corrections both validate
source lineage, configured classifications and the integrity of inherited and
direct evidence before becoming official. Missing or corrupt evidence prevents
submission. Ordinary submissions require effective gross-cash and actual-cash
facts; duplicate and superseded facts do not satisfy these requirements. An owner
resolution may expose missing historical actual cash: the result remains partial,
while independently known sales, expenses, profit and expected deposit remain
available. Actual cash and its discrepancy stay null until recorded; a recorded
zero remains zero.

Ambiguity affects dependent metrics only: for example, uncertain expenses leave
known sales and gross profit available, while cash-paid expense uncertainty
affects expected cash and deposit. `known_financial_subtotals` exclude uncertain
facts and are labelled as subtotals. Migration 0042 marks potentially ambiguous
unlinked submitted corrections created before the 0041 workflow, including
legacy replacements, propagates uncertainty to descendants and invalidates
affected current calculations. New unlinked facts created under the later
explicit-copy workflow are not inferred to be duplicates.

Direct classification changes require a reasoned owner correction. A submitted
financial correction that changes accounted sales, including product attribution,
creates an owner-review flag without blocking the submission. The flag captures
the prior and corrected facts and sales, product impacts, submitting actor, time
and correction reason. When an unresolved classification or incomplete source
prevents an impact calculation, the flag reports an unknown impact. `revenue_review`
on the submitted revision and financial result exposes the correction's flag;
`pending_revenue_reviews` on results and the trading-day count keep earlier
unreviewed flags visible after later corrections. Results remain official without
approval.

Owners can list `GET /api/station/financial-correction-reviews/` (optionally
`?pending=true`) and acknowledge a flag with `POST
/api/station/financial-correction-reviews/{id}/review/` and a nonblank `note`.
The acknowledgement records owner and time; an identical retry is idempotent.
Historical flags are retained. Migration 0039 backfills identifiable prior
corrections from their recorded facts without inventing attribution or review.
First replacements of legacy financial entries are also flagged with unknown
historical impact because legacy cash-banked facts do not establish gross cash
sales. The original legacy transaction values remain visible in the flag.
Notifications are deferred to Milestone 6. The flag signals a revenue change,
not proof of misconduct: the system does not infer intent from transaction amounts.

Price provenance includes the selected legacy row, original value and rejection
reason for invalid negative legacy values; such values never enter calculations.
Migration 0037 invalidates older current financial snapshots while preserving
their payloads and all input records. Recalculate to apply these safeguards.

### Banking capture and reconciliation

`GET/POST /api/station/bank-deposits/` lists current station deposit versions or
records one. POST accepts `idempotency_key` (UUID), `deposit_date`, positive
`amount`, optional `bank_account`, `reference`, `notes`, and `allocations`
(each with `trading_date`, positive `amount` and optional `product_type` PMS or
AGO). Allocation totals cannot exceed the deposit. A nonblank bank account and
reference combination identifies at most one current station deposit. Identical
replays by the original actor return the same record; changed replays return
400. To correct a deposit, submit the complete replacement with a new key,
`supersedes` identifying its current version and a nonblank `reason`. Prior
versions remain accessible through `GET /api/station/bank-deposits/{id}/` or
`?history=true`.

`GET /api/trading-days/{date}/bank-reconciliation/` reports the expected deposit
from the current financial result, actual allocations, nonnegative outstanding
and excess, signed discrepancy, provisional Monday–Friday deadline and status.
Missing expected cash remains null. Owners configure effective-dated calendars via
`GET/POST /api/station/banking-calendar/` using `effective_from`, integer
`working_weekdays` (Monday=0), optional `excluded_dates` and `reason`. A same-date correction requires `expected_revision`; identical retries by the same actor are idempotent.
`POST /api/trading-days/{date}/bank-reconciliation/verify/` requires an owner
and JSON `reason` and `observation_version` from the GET response reviewed by
the owner. Changed inputs return 409 until the owner reviews the new version.
An unchanged retry with the original reason returns the recorded verification.
A later change in the calculation, allocations or calendar removes current verification
without deleting its audit record. Incomplete reconciliations cannot be verified.

`GET /api/station/exports/submitted-facts/?start=YYYY-MM-DD&end=YYYY-MM-DD`
is an owner-only export of latest submitted stage facts, including stages that
need review, without requiring a successful calculation. Optional `stage` is
`operational` or `financial`; JSON is paginated at 50 records using `page`.
`export_format=csv` streams CSV with each stage detail encoded as JSON. Ranges
are limited to 367 days. Evidence is referenced by ID and remains subject to
its own download permissions. Legacy combined entries are not included in this
stage export; the existing legacy APIs remain separate.

Banking `POST /api/trading-days/{date}/bank-reconciliation/` records an
immutable input-versioned reconciliation snapshot (201; identical input retry
returns 200). `GET` reports the live calculated status and matching
`result_version`, or null when inputs have changed. `?history=true` lists saved
snapshots with a `current` marker; snapshot status is as of its calculation
time. Reconciliation remains independent of deposit recording.

`GET /health/live/` reports application liveness. `GET /health/ready/` checks
database connectivity and the configured evidence storage sentinel. A failing
probe returns 503 with component status and generic details. Worker health is
checked independently.

`GET /api/station/oversight/daily/?start=YYYY-MM-DD&end=YYYY-MM-DD`
is an owner-only, 31-day-per-page view of stage status and current physical,
financial and banking results. Missing dates remain visible. Optional `product`
filters product result rows and omits station totals and shared banking amounts.
The response does not aggregate values across days.

Each day has `attention`, an ordered list (high, medium, low severity) of
`{code, severity, message}` with optional `amount`, `litres`, `product`, `tank`,
`stage`, `revision`, `answer`, `category`, `level`, `net` and `alert_id`. Amounts
are positive decimal strings; the code gives the direction. Codes are
`overdue_record`, `missing_record`, `record_needs_review`, `calculation_failed`,
`calculation_pending`, `calculation_partial`, `calculation_outdated`, `incomplete_answer`, `blank_line`,
`fuel_shortage`, `fuel_excess`, `reading_above_capacity`, `tank_rise`, `fuel_movement`, `new_credit`, `delivery_shortage`, `delivery_excess`,
`delivery_date`, `delivery_tank_not_in_use`, `movement_exceeds_fuel`, `repayment`, `expenses`, `sales_shortfall`, `sales_excess`, `negative_expected_cash`,
`cash_shortfall`, `cash_excess`, `price_change`, `price_set_by_manager`, `correction_waiting` and
`records_incomplete`. Messages come from saved results. A sales finding with
`level: "station"` and `net: true` is not a result for any one fuel. The list is never
empty for a day whose records or results are incomplete. `price_set_by_manager` is
information without an alert, medium when it replaced a price and low when there was none: a manager set or changed the selling
price effective on that day before its first financial submission. It adds
`old_price` (absent when there was none), `new_price`, `changed_by` and `changed_at`, and when
the litres are known `litres`, `pump_revenue_at_old_price` and `pump_revenue_at_new_price`.
A manager's cut is repeated as low, with `since`, on later recorded days while it applies,
until an owner sets a price or reviews its `price_change` alert. Saving the same price again
keeps the first date.
There is one entry per change; saving the same amount is not listed, and later
changes appear only as `price_change`. `blank_line` has `category` and `lines` (names):
one medium entry per blank cash, POS, transfer or counted-cash line, and one low entry
each for all blank credit customers and all blank expense lines. A category with no
answer at all is reported only as `incomplete_answer`, and `product` views omit blank
lines. `fuel_movement` lists each non-zero movement
with `kind`, `litres`, `tank`, `product`, `through_nozzle`, `description`, `movement` (row ID)
and, for metered fuel with a known price, `amount` at the selling price: medium for `return`
and `other`, low otherwise. Fuel straight from a tank has `cost_amount` at the landing cost
instead, and the message says when no reason was written. `new_credit` (low) has the day's total `amount` and `customers`
(`name`, `amount`). `repayment` (low) has the same shape and is never part of expected cash.
`expenses` (low) has `amount`, `cash_amount` and `expenses` (`description`, `amount`,
`payment_method`). `movement_exceeds_fuel` (high) is an entry larger than the fuel that moved,
with `litres` and `moved_litres`; it also covers a tank whose pumps recorded more than it can
have held, without `tank` only for pumps that have no tank mapping. `reading_above_capacity` (high) has `tank`, `product`, `reading`
(`opening`, `closing` or `delivery`), `litres`, `capacity` and, for a delivery, `delivery`.
`delivery_tank_not_in_use` (medium) has `tank`, `litres` and `delivery`. `fuel_shortage` and
`fuel_excess` add `booked_elsewhere` (`tank`, `litres`, `kind`: `movement` or `delivery`) for
entries of that fuel on a tank not in use. `reading_impossible: true` on any finding means its
figure rests on a reading or delivery that is not possible and cannot be relied on; a high
entry names that reading. A tank's capacity is optional: without it, impossible tank readings and
deliveries cannot be caught there, and no finding asks for it. `tank_rise` (high) is a tank holding more than its opening and recorded
deliveries allow. A finding with `at_least: true` is the least shortage that remains
however the uncertain amounts turn out, never an exact figure, with the readings assumed right. Comparisons with the
tank-based sales estimate and calibration are not repeated here; they remain in
the results and alerts.

`POST /api/station/recalculate/` allows an owner to retry a bounded range of up
to 31 days with `start` and `end`. Dates are processed chronologically, physical
before financial; a failed physical calculation prevents its dependent financial
calculation for that date. Each day reports its own result, so a failure does
not undo saved submissions or prevent retry. For invalidated inherited openings the physical calculation derives a new
opening from the latest eligible submitted predecessor and records its source in
the result, without changing submitted readings. Missing dates and unreviewed
predecessors remain unavailable.

Submission calculates automatically, as do changes to selling or landing prices,
product settings and verified openings; those POST responses add
`recalculation: {calculated, pending}` with the affected dates. Operators finish
pending or failed dates with `manage.py retry_calculations --station ID --owner ID
[--limit 31]`, which should be scheduled (see DEPLOYMENT.md). It works in date order, skips closed months, reuses current results and
exits with an error if a calculation fails again.

`GET /api/station/recalculate/` lists up to 500 persisted observations from
automatic invalidations and individual or range calculation attempts, including
the latest status, actor, attempt count, resulting calculation ID and
`period_closed` flag. Migration
0053 backfills identifiable missing-result obligations. A blocked range date returns `blocked_closed_period` for both calculations.
Open dates are processed independently. Closed-period attempts preserve the
existing obligation and its attempt count. An access revocation stops further
processing with 404, and dates committed before it remain saved.

Bank evidence: POST multipart `file` and UUID `idempotency_key` to
`/api/station/bank-deposits/{id}/evidence/`; accepted files are PDF, PNG or
JPEG up to 10 MiB. Owners and the deposit's recording actor can upload. A
same-key replay verifies stored bytes. `GET /api/station/bank-evidence/{id}/`
returns a private attachment after integrity verification; missing or corrupt
bytes return 409 and storage failures return 503. Owners and the original
uploader can POST the original matching `file` to the same path plus `recover/`.
A verified recovery copy is added without modifying the original record or
object. `GET .../recover/` lists restoration events. Recovery retries with an
already valid copy add no event. Deposit correction detail explicitly lists
inherited evidence with its original deposit ID. Reconciliation verification
checks the evidence attached to allocated deposit versions and their ancestors.

`GET /api/station/banking-obligations/?start=YYYY-MM-DD&end=YYYY-MM-DD`
returns a 31-date page of reconciliation states, including dates with missing
expected cash. Optional `page` and `status` filters apply; the status filter is
applied within each date page. Current financial results are used only if their
financial, operational and physical sources still match official revisions.

To void a mistaken deposit, POST a correction with its current `supersedes` ID,
a new idempotency key, `voided: true`, the previous amount, an empty
`allocations` list and a reason. The voided current version contributes no
allocations; previous versions and their evidence remain accessible.

`GET /api/station/accounting-months/YYYY-MM/` is owner-only and reports current
closure state, audited events and an inspection of missing/review-required
submissions, incomplete calculations and identified physical, financial, cash,
banking and correction-review discrepancies. `POST` accepts `action` (`close`
or `reopen`), a nonblank `reason`, UUID `idempotency_key`, and optional
`allow_incomplete`. Closing an incomplete period requires explicit
`allow_incomplete: true`; the inspection is retained with the closure event.
Identical retries return the existing event. Closing is a provisional workflow;
it does not imply statutory accounting completeness.

A closed month prevents new or corrected official submissions and relevant
banking and dated configuration changes. A historical mutation that invalidates
later closed periods also requires those periods to be reopened first. Replays
of existing submissions, deposits and drafts remain available. Identical-byte
evidence recovery and review actions remain possible. Station locks serialize
closure with the guarded writes. Direct physical and financial calculation
requests and banking snapshot/verification writes return HTTP 409 while
closed. Historical reads, closure inspection and live banking reads remain
available. A recalculation that would invalidate results or obligations in a
later closed period is also blocked until that period is reopened. Calendar
based overdue labels can still advance with time. The policy is provisional
pending owner confirmation.

`GET /api/station/alerts/` lists station-owner and supervisor alerts with date and active filters
and 50-item pagination. `POST` the same route with `start` and `end` (maximum
31 days) refreshes detection. Alert details distinguish an active detected
condition from its review state. Owners and supervisors POST `action` (`acknowledge` or
`resolve`), `reason` and UUID `idempotency_key` to
`/api/station/alerts/{id}/review/`. An active detected condition cannot be
resolved; acknowledgement does not change its underlying data. Repeated
identical review requests return the original event.

Kind `incomplete` has subject `product`, `payment_method`, `deliveries` or a
category and clears when the answer is given. Kind `price_change` has the fuel as
subject. Recalculation never clears it: either review action closes it, and only a
newer price change reopens it. `pump_financial` and `expected_financial` have
subject `station`, `details.level: "station"` and `details.net: true` when no fuel can
be compared; the same difference is never also raised for a fuel.

`GET/POST /api/station/notification-recipients/` lists or sets an owner-managed
recipient (`email`, `active`, `reason`) for that station. Configuration changes
have audit records. `GET /api/station/notification-outbox/` exposes delivery
status and generic failure details. Operators run `manage.py
refresh_station_alerts --station ID --start YYYY-MM-DD --end YYYY-MM-DD` and
`manage.py deliver_alert_notifications --station ID` on a schedule. Email
notification obligations are deduplicated per alert occurrence and recipient;
provider delivery remains at least once across process crashes. Owners must
confirm recipient and escalation policy before production use.

`GET /api/station/reports/periods/?start=YYYY-MM-DD&end=YYYY-MM-DD&group=monthly`
is owner-only. Group is `daily`, `weekly` (ISO week), `monthly`, `yearly` or
`custom`; `product=PMS|AGO` is optional. Daily/weekly ranges are bounded to 367
days, other groupings to 1,831 days. Results are paginated 50 periods per page.
Every metric includes `total`, `known_subtotal`, `known_days`, `expected_days`
and `complete`; an incomplete total is null. A metric that uses pump figures from a day
with an impossible meter reading adds `reading_impossible_dates`. Each period has `notes`,
plain sentences naming those dates and the days whose records are missing or need review;
show them beside the totals. Product net metrics are named
`*_net_before_shared`, and shared banking values are omitted. Stock is exposed
as dated inventory snapshots, not summed in period totals.

Owner `GET /api/station/exports/period-report/` takes `export_format=xlsx|pdf`
and `report_type=period|inventory|alerts`. Period exports use the period query
parameters and permit at most 50 periods; inventory is a current source-dated
snapshot and does not accept date filters; alerts use the alert-list filters and
permit at most 50 results. Reports are operational, not statutory accounts.
Every row of these exports ends with a `Note`: which totals rest on an impossible meter
reading and when, how many days an incomplete total covers, a closing reading above the
tank's capacity or an unknown capacity, and whether an alert's figure is unreliable or only
the least shortage. Period notes come before the period's totals, and a line at the top says
when there are any. In the business audit, a resolution's `before` or `after` result has a
`note` when its pump figures rest on an impossible reading. The submitted-facts and
historical exports hold no figures worked out from these readings.
`GET /api/station/exports/business-audit/?start=YYYY-MM-DD&end=YYYY-MM-DD`
returns paginated historical submitted facts and business audit records. Optional
`kind` is `stage`, `deposit`, `ambiguity`, `financial_review`, `month` or
`alert_review`; `export_format=csv` streams up to 10,000 records. A deposit made
outside the date range is included when it allocates to a date inside the range.
All exports are station-owner scoped.

New stage evidence uploads accept files up to 10 MiB. Recovery can use the
original larger object for evidence recorded before this limit.

## Session, station selection and security

API paths include the full `/api/` prefix in this section. Browser clients send
cookies on all requests and `X-CSRFToken` for unsafe methods. Use a trailing
slash. Read the server-generated `X-Request-ID` for correlation. An audit
preflight or read completion failure returns 503. A successful committed
mutation may return `X-Security-Audit: incomplete` if completion logging fails.

| Method and path | Access and contract |
| --- | --- |
| GET `/api/auth/csrf/` | Public. Sets the CSRF cookie and returns `{"csrfToken":"…"}` (200). |
| POST `/api/auth/login/` | Public, CSRF-protected. JSON `username` and `password`. Returns the rotated token (200), validation errors (400), invalid credentials (401), CSRF rejection (403), or rate limit (429). |
| POST `/api/auth/logout/` | Authenticated with CSRF. No body required. Returns `{"detail":"Signed out."}` (200). |
| GET `/api/auth/me/` | Authenticated. Returns ID, username, role and selected station/organisation or null, and explicit `platform_capabilities`. Session invalidation returns 403. |
| GET `/api/auth/stations/` | Authenticated. Returns `{"stations":[{"id":1,"name":"Demo Central","organization_id":1}]}` (array may contain multiple grants). |
| GET `/api/auth/organizations/` or `/api/security/organizations/` | Lists active matching organisations for the actor. Platform admins see all. Rows have `id,name,active,created_at`. |
| POST `/api/security/organizations/` | Platform admin. JSON `name,reason,idempotency_key`. Returns `id,name,replayed` (201); a replay returns `id,replayed` (200). |
| POST `/api/security/organizations/{organization_id}/stations/{station_id}/attach/` | Platform admin. JSON `reason,idempotency_key,grants:[{user_id,role}]`. All active non-platform legacy station users require an explicit grant. Returns `id,station,replayed`. |
| GET `/api/security/stations/{station_id}/access/` | Selected station owner or platform admin. Lists `id,user_id,username,role,active,account_active`. |
| POST `/api/security/stations/{station_id}/access/` | Same scope. JSON `user_id,action,reason,idempotency_key` with `grant\|revoke`. Owner operations require an active matching membership and exclude owner/platform subjects. Returns `id,user_id,active,replayed` (201), replay `id,replayed` (200). |
| POST `/api/security/organizations/{organization_id}/members/{user_id}/deactivate/` | Platform admin or owner with access to every affected active station assignment. Owners can deactivate non-owner and non-platform subjects. JSON `reason,idempotency_key`. Returns `id,user_id,revoked_stations,replayed` (201). |
| POST `/api/security/organizations/{organization_id}/state/` | Platform admin. JSON `active,reason,idempotency_key`. Returns `id,active,replayed`. Suspension revokes existing sessions. |
| GET `/api/station/security-events/` | Selected station owner. Security events for that station and its current organisation. |
| GET `/api/security/events/` | Platform admin. Security events across the platform. Both event endpoints take `start,end,action,outcome,page` and return `count,page,page_size,results` (50 items). |
| GET `/api/security/monitor/` | Platform admin. Returns `since,threshold,failed_logins,denied_or_missing_requests,frequent_exports,access_changes,unfinished_audit_requests,interpretation`. |

Access mutations require UUID keys and nonblank reasons. Reuse an unchanged
key and request from the same actor when retrying an uncertain write. Invalid
input or a reused key with a changed request returns 400. Unauthorised scope
or unavailable resources return 404. Session changes can require sign-in
before retrying. Explicit selection never grants access by itself. Managed
station access requires active, role-matching organisation and station grants.

The identity response always has boolean `platform_capabilities` keys
`access_administration`, `security_audit` and `security_monitoring`. They
describe active staff-superuser authority independently of the operational role.
For platform use omit `X-Station-ID` on `GET /api/auth/me/` to obtain the
default identity context. Omit it on `GET /api/auth/organizations/` when
listing globally, and on all platform requests to `/api/security/` routes
listed above, including platform station grant management and membership
deactivation. Those platform endpoints reject the header with 404. Station
owners retain the normal selected-station context for their authorised
station access operations and station security events.

The demo owner receives this shape from `GET /api/auth/me/`.

```json
{"id":1,"username":"demo_owner","role":"owner","station":"Demo Central","station_id":1,"organization_id":1,"platform_capabilities":{"access_administration":false,"security_audit":false,"security_monitoring":false}}
```

Selected fields from a demo `GET /api/trading-days/2026-01-02/bank-reconciliation/` response:

```json
{"trading_date":"2026-01-02","financial_calculation":null,"expected_deposit":null,"allocated_deposits":"50","allocation_ids":[1],"evidence_ids":[],"calendar_id":null,"due_date":"2026-01-05","outstanding":null,"excess":null,"discrepancy":null,"calendar":"provisional_monday_friday","status":"unavailable","reason":"Current expected deposit is unavailable.","verification":null,"result_version":null}
```

## Historical workbook investigation

Owner-only `GET /api/station/historical/` uses the normal selected-station and
organisation access checks. It cannot read another station's batch by ID.

- `start` and `end` are inclusive trading dates with at most 367 calendar days.
  `product` is optional (PMS or AGO). `grouping` is daily, weekly (Monday),
  monthly, yearly or custom. The default is custom.
- Results have product, trading date, version ID, predecessor, current marker,
  import ID, provenance-linked inputs, manager metrics and independent metrics.
  `history=true` adds superseded versions. Period coverage always uses current
  versions and excludes dates covered by an ordinary entry.
- A metric reports basis, decimal-string value or null, missing dependencies,
  and original manager cell/value when comparable. Delta is independent minus
  manager. Coverage includes known subtotal and available/expected product days.
  The default denominator expects both products for each selected date.
- `imports=true` lists the most recent 100 batches with their date scopes.
- `batch=<id>` returns the immutable plan, operator, original workbook hash,
  and source cells. Optional `date` and exact `sheet` filter source rows.
  Invalid dates and original period summaries remain available in unfiltered
  source results.
- `export_format=csv|json|xlsx|pdf` exports the historical report. CSV, XLSX
  and PDF use the same report rows. JSON retains the detailed response.
- Daily oversight adds `historical_products` to each row. Official stage
  status and existing operational reporting retain their original semantics.

A historical product result and an equipment-backed ordinary result can have
different coverage, basis and units. Compare them separately. Historical
reported-input arithmetic is distinct from conditional or platform metrics.

Remediation adds `source_coverage` to the owner period report and
`reconciliation_sources` to daily oversight. Populated ordinary metrics take
precedence for their exact product/day/metric selection; incomplete results
supply only their available values. Series with different provenance or
calculation bases are tracked separately and never summed together.
Workbook evidence remains visible alongside the selected daily result.
Historical source results accept `workbook`, exact `sheet`, `cell`, `product`,
`date` and `page`; bulk results contain at most 250 cells. Owners can query
`attempts=true` to inspect their selected station's append-only import audit.

Current reviewed ordinary stock and pump values define their raw gap together.
If only one ordinary component is available, the selected gap is unavailable
and the independent workbook gap remains in the historical comparison.
Submitted and available legacy calculations have a separate station-level
`legacy.station.*` series for unfiltered reports, with station-day coverage.
Legacy values are never allocated to individual products. Unified PDF and XLSX
reports use separate source-series columns. Historical flat exports distinguish
strict arithmetic, verified formula inputs (including derivation terms) and the
assumptions used for workbook scenarios.

## Owner controls

Only the station's owner can use these. Managers and reviewers get 404. None needs an organisation.

- `GET /api/station/setup/`: what is set up and what is missing (`start_date`, counts, `pumps_without_tank`,
  `pumps_without_nozzle`, `tanks_without_size`, each fuel's current prices, active `managers`). A pump counts
  as joined to a tank only through a current dated mapping, the one the calculations use.
- `GET /api/station/start/?date=`: every nozzle and tank in use that day with any opening already known.
  `POST` with `{date, readings: [{nozzle | tank, reading}]}` saves the openings and the start date together,
  or nothing. It works once, for a date no later than tomorrow with no record started on or after it.
  A missing reading is refused; an explicit `0` is a reading.
- `GET /api/station/activity/?start=&end=&person=&kind=&page=`: who did what, newest first, 50 a page. The default is
  the last 30 days and the longest is 92. Kinds are `record`, `price`, `money`, `setup`, `people` and `signin`. It is read from the
  stored records and the security log; nothing is written for it.
- `GET /api/station/people/`, `POST` with `{username, name, role, password}`: `role` is `manager` or `supervisor`.
- `POST /api/station/people/{id}/` with `{action: password | off | on, password?}`: a new password and switching off
  end that person's sessions. Owners, and people who also work elsewhere, cannot be changed here.
- `POST /api/auth/password/` with `{current, password}`: anyone's own password. Their other sessions end.
