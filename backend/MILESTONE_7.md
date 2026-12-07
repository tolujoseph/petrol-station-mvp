# Milestone 7 — owner reporting

Station owners can inspect paginated daily stage status, current physical and
financial calculation payloads, and banking reconciliation. Missing stages and
missing or stale results are explicit. Product-filtered daily views omit station
and shared banking totals. Inventory is a source-dated snapshot with freshness,
capacity and threshold provenance; stock snapshots are not summed across days.

The period endpoint groups a selected date range by day, ISO week, month, year or
one custom period. Each metric includes the number of known days, expected
calendar days, an explicitly labelled known subtotal and a total only when every
requested day is known. Missing, unreviewed or stale inputs never become zero.
Physical movement, financial, sales-method, cash and banking metrics retain
separate expected and pump values and shortage/excess directions. Product net
profit is explicitly before shared expenses; deposits and expenses are not
allocated to products without source attribution. Zero recorded optional sales
categories remain distinct from a missing mandatory gross-cash fact. Repayments
are never counted as sales.

Owners can filter the alert review view by date, active state, kind, product and
review status. Detected financial and physical discrepancies expose their source
result and applicable tolerance where available. Raw submitted-stage exports and
historical business-audit exports do not depend on calculation success; the latter
includes submitted revisions, deposit versions, financial review and resolution,
month events and alert reviews. Legacy combined entries are not yet included in
these newer raw export endpoints and remain accessible through legacy read APIs.

Owner exports provide XLSX and PDF period reports, source-dated inventory and
filtered alert/review records. Raw submitted facts and business audit records also
support CSV. XLSX stores text as inline strings to avoid treating data as formulas;
PDF is generated with the standard library. Exports are bounded rather than
silently truncated, show generation time and completeness, and are operational
reports rather than statutory financial statements. Production reader and
accessibility compatibility require independent verification. The current owner
model remains station-scoped. Multi-organisation users select an explicitly
authorised station for each request. Tenant-wide aggregates are deferred.
