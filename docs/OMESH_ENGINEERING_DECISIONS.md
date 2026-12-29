# Omesh engineering decisions

Authority: *Omesh Product Requirements & Backend Acceptance Specification* v1.0, 28 December 2026 (rules R01–R36, cases A01–A10).

## D1. Ask for every answer that affects reconciliation; never force an allocation
R13 and A04 forbid forcing a product allocation, and R16 preserves unknown categories. The defect was that a missing answer was silent. An answer is therefore required, and "not sure" is a valid answer that stays visible to the owner.

## D2. Submission contract
**Financial facts**
- `product_unknown` (boolean, default false). Mutually exclusive with a non-empty `product_type`. Sales facts (`gross_cash_sales`, `pos_sales`, `sales_transfer`, `credit_sales`) need `product_type` or `product_unknown: true` at submission.
- `payment_method` on `expense` facts must be non-blank at submission. The manager UI sends `cash`, `pos`, `bank_transfer`, `credit` or `unknown`. Existing recorded text is preserved.

**Revisions**
- `confirmed_none` (list of strings, default `[]`): categories the manager explicitly says did not happen. Operational key: `deliveries`. Financial keys: `pos_sales`, `sales_transfer`, `credit_sales`, `repayment`, `expense`.
- At submission, `deliveries` (operational) and `pos_sales`, `sales_transfer`, `credit_sales`, `expense` (financial) each need at least one row or a `confirmed_none` entry. `repayment` is optional. A category cannot have both rows and a `confirmed_none` entry.
- Accepted by `PATCH /stage-revisions/{id}/`, returned by every revision representation, copied into correction drafts.

**Draft saves accept missing answers. Only submission rejects them**, with HTTP 400:
```json
{"detail": "Some answers are missing.",
 "missing_answers": [{"code": "product", "category": "pos_sales", "fact": 12, "message": "Choose the fuel for POS sales, or choose Not sure."}]}
```
Codes: `product`, `payment_method`, `category`, `deliveries`. `fact` is null for whole-category answers.

## D3. Automatic processing
The submission commits first. Physical then financial calculation runs straight after, in process. `RecalculationObligation` is the durable record of pending and failed work, so no queue or worker is added. A calculation failure never undoes a submission. The submit response carries
`"processing": {"physical": {"status", "id", "reasons"}, "financial": {...}}`. A management command retries pending and failed obligations.

## D4. Incomplete is visible
Financial payloads carry `incomplete: [{"code", "message", "amount", "fact_ids"}]`. When product attribution is unknown, station-level pump revenue against recorded sales is still shown and alerted. It is labelled station-level and never presented as a product result (R17).

## D5. Price changes after submission
A permitted current-day change is still accepted (R15). The calculation records `price_changes_after_submission` with old and new price, author, time, reason, and the pump comparison at both prices. A `price_change` alert stays active until reviewed. Earlier calculation versions are kept.

## Open business questions
1. Should a manager be blocked, rather than flagged, when changing today's price after the financial record is submitted?
2. No station-level money tolerance is agreed (₦1,000 is per product). Any non-zero station-level difference is currently shown.
3. Must a manager give a reason for every price change, or only for a second change on the same date (current behaviour)?

## D6. Raw fuel difference follows R10
Chargeable pump volume minus sales-related tank volume. The earlier code compared unadjusted volumes, so recorded own use looked like a shortage. Results stored under the old method are marked, not relabelled. After deployment run `manage.py retry_calculations --station ID --owner ID --outdated` (preview), then add `--apply`.

## D7. Openings may be corrected over calculated results
An owner can correct a verified opening after results exist, with a reason. Otherwise automatic calculation would lock openings immediately. Earlier results are kept. **To be confirmed with the owner.**

## D8. Blank named lines are reported, not blocked
A named POS or transfer line left empty does not stop submission, but the owner is told. An explicit zero clears it. Zero sales need no fuel choice.

## Further business questions
4. When a pump meter is replaced or reset, the manager cannot submit until the owner acts. Is that acceptable during the pilot?
5. Should "old credit paid back" need an answer every day? It is optional now.
6. Managers can open the pump revenue figure before entering money, through the API. Should it be hidden until the money record is sent?
7. A cash repayment that is not recorded cannot be detected. Ask about it daily (see 5)?

## D9. Uncertainty never hides a provable shortage
Where part of the money is "not sure", results state the minimum shortage that holds however the uncertain amounts are allocated, worded "at least". It is never presented as an exact figure.

## D10. The server rejects backwards nozzle meters
R09. A replaced or reset meter needs an owner's reasoned, audited action. Unexplained returns and "other" fuel use need a description.

## Questions raised by the owner screens
8. Reviewers (supervisor role) see differences but not daily figures, photos or corrections, and the server lets them add remarks and settle alerts. What should a family reviewer be able to see and do? Permissions are unchanged until this is answered.
9. Should tank-based estimates raise alerts during the pilot? They are hidden by default in the differences list, with a count.

## D11. What the software cannot detect
From the entries alone: a repayment nobody records, a delivery under-declared as both bought and received, a meter and tank both misread by the same litres, overcharging customers, and an invented credit customer. These need photographs, supplier invoices, terminal totals or a phone call. Small shortages inside tolerance raise no daily alert but add up in period reports. The owner guide should say so.

## D12. A false accusation is as serious as a hidden shortage
A minimum shortage is shown only when it holds even if the entries behind it are doubtful. Impossible readings prove nothing and give no minimum.

## Business question 10
What is a normal daily allowance for the generator and station vehicles? Own use above it could then be shown as serious. Until then own use is listed as a minor item whatever its size.

## D13. Business answers of 28 December 2026
Answers to the open questions above. They replace the parts of D10 and questions 4 to 9 that differ.
- After the day's money record is sent, only the owner changes that day's price. A manager who sees a mistake sends another record for the same day.
- Reasons for price changes, the tolerance (NGN 1,000), generator fuel and optional credit repayments stay as they are.
- Reviewers (supervisor role) read the daily figures, photos, history and reports. They still change nothing except remarks and alerts.
- Managers never receive expected sales, from the screen or the API.
- The owner may correct a verified opening after results exist, with a reason. Earlier results are kept.
- Daily work never waits for the owner. A meter reading below its opening is refused once, then accepted when the manager says the pump shows that number. It is stored (`lower_confirmed`), proves no sales, and the owner sees a serious finding. Entries on a tank not in use are accepted and shown to the owner. A past day with no saved equipment uses the current equipment.
- Tank-based estimates raise alerts.

Still needs the owner: first setup of pumps, tanks and verified openings, and passing one manager's unfinished draft to another.

## D14. The owner runs the station without a developer
The owner can start daily records, add managers and reviewers, reset their passwords, switch them off and read an activity log. These work at a station with no organisation. An owner cannot create or change another owner, or change someone who also works for another business. The log is read from the records and the security log already kept, so it adds no second history that could disagree. The home page asks for an action only while something is open: a difference with a remark is no longer asked for, but stays under Problems.

## D15. Station answers of 29 December 2026
- Tank sizes are optional and nobody is asked for them. A tank is checked from yesterday's reading, today's reading, deliveries and what the pumps show. The `tank_capacity_missing` note is gone. Without a size, a number above what the tank can hold is not caught.
- The owner adds and removes payment lines. A removed line stays on the days that used it.
- Prices are set by the owner or the manager with the first readings. The owner is asked once for a price that is missing or older than 30 days before the first day.
- The recorded pump-to-tank links are correct.
- Daily records start fresh, not back-dated: a past start would need the exact readings of that past morning.
