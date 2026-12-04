# Frontend integration

[API.md](API.md) defines the wire contract. Use the server's official revision,
completeness, monetary values, flags and result provenance for all displays.
Keep decimal amounts as strings through forms and submit dates as station
trading dates in `YYYY-MM-DD`. The inclusive supported business-date range
is `0002-01-01` through `9998-12-31`. Month selectors use `YYYY-MM` in those
years. The API returns a field error (400) for unsupported input. The server supplies the submission deadline
with its offset.

## Local demo

From `backend/`, with the locked environment available:

```sh
uv sync --locked
demo_dir=$(mktemp -d /tmp/petrol-frontend.XXXXXX)
export DJANGO_DEBUG=True
export DJANGO_SQLITE_PATH="$demo_dir/demo.sqlite3"
export DJANGO_MEDIA_ROOT="$demo_dir/media"
uv run --locked python manage.py migrate
uv run --locked python manage.py seed_frontend_demo
uv run --locked python manage.py runserver localhost:8000
```

Use `http://localhost:5173` for the frontend and `http://localhost:8000`
for the API. Keep the hostname consistent. All demo accounts use
`demo-local-password` and the seed command requires a fresh debug SQLite
database.

| Account | Scope |
| --- | --- |
| `demo_owner` | Central and East, same organisation |
| `demo_manager` | Central, can collect and submit both stages |
| `demo_reviewer` | Central alert review |
| `demo_other_owner` | Coast, a separate organisation |
| `demo_legacy_manager` | Explicitly unassigned legacy station |
| `demo_platform_admin` | Platform access administration and platform security audit |

Central has a financial submission and 50.00 allocated to 2 January 2026,
a financial draft on 3 January, missing operational submissions, overdue alerts,
and a closed December 2025. A known allocation may coexist with an unavailable
expected deposit. Coast is available for cross-organisation rejection tests.

## Session and station selection

1. Fetch `GET /api/auth/csrf/` with credentials. Send its `csrfToken`
   as `X-CSRFToken` when posting `{username, password}` to
   `/api/auth/login/`. Store the rotated token returned by the login in
   memory. Send credentials and the current token on every unsafe request.
2. Fetch `GET /api/auth/me/`, `GET /api/auth/stations/` and, when useful,
   `GET /api/auth/organizations/`. Use the selected station ID in the
   `X-Station-ID` header on scoped requests. Clear station-specific data
   and cancel stale requests on a station switch. Store caches by station
   and user. Treat station selection as context, with authorisation always
   decided by the API. Use the identity response's `platform_capabilities`
   booleans to show platform access administration, audit and monitoring.
   Fetch the platform identity without a station header. Omit `X-Station-ID`
   for global `/api/auth/organizations/` and all platform `/api/security/`
   requests, including platform station access and member deactivation.
   An owner acting on a selected station continues using that station's context.
3. Handle an expired or revoked session by refreshing identity without the
   station header and prompting sign-in on 403. A 404 with a valid session
   may mean the selected grant or object is unavailable. Refresh the station
   list, clear inaccessible data and keep only valid selections. Send
   `POST /api/auth/logout/` with CSRF and clear client session state.

## Manager workflows

- Use `GET /api/trading-days/{date}/` for the deadline and independent
  operational and financial tabs. Show the official revision and the open
  draft independently. Open an existing draft by ID, or
  `POST /api/trading-days/{date}/{stage}/draft/` with an empty body.
- For operational capture, use the draft's equipment snapshot and opening
  provenance. PATCH readings, deliveries and non-sales movements through
  `/api/stage-revisions/{id}/`. Upload the original evidence file using
  the row ID and a stable UUID. Refetch the revision for its latest version.
- For financial capture, fetch the applicable dated prices and financial
  field configuration. Preserve recorded classifications and optional
  product attribution. Use the precise fact classification returned by the
  server, including repayments and unresolved ambiguous items. A financial
  fact submission can succeed while physical or calculated financial data is
  unavailable.
- PATCH and submit using the latest `expected_version`. On stale version
  or a lost response, fetch the revision and compare server values before
  sending another update. For a correction, start a draft with the official
  revision ID and a nonblank reason. Keep the prior official values visible
  until the replacement submits. Genuine duplicates can replay the same
  request. A changed operation needs a fresh key where keys are supported.
- Record deposits and dated allocations independently. Preserve the UUID
  across uncertain responses, show deposit evidence and provenance, and
  refetch the current deposit before a correction or void. Compare expected
  and allocated values as returned by reconciliation. An unknown expected
  value leaves the gap unknown.

## Owner workflows

- Present daily oversight and period reports for the selected station.
  Apply product filters on the server. Show per-metric known subtotal and
  coverage alongside complete totals. Shared expenses and station banking
  values have no implied product allocation.
- Manage equipment, mappings, verified openings, dated prices, reconciliation
  settings and financial fields through their configuration endpoints. Show
  effective dates and revision-sensitive validation. Review inventory
  snapshots and the physical, financial and discrepancy results separately.
- Inspect official revision history, recover evidence with the original
  bytes, resolve ambiguous facts with a reason, review financial corrections,
  and run bounded recalculations. Drill into source IDs and old versions when
  a current snapshot becomes unavailable. Review alerts independently of
  source corrections. Supervisors have access to alert workflows.
- Review deposit allocations, calendar and reconciliation input versions.
  Send the reviewed `observation_version` with the verification reason. If the
  API returns 409, refetch the reconciliation and ask the owner to review it again.
  Preview the month inspection before close, obtain explicit acknowledgement
  for incomplete conditions and require a reason for reopening.
- Export PDF/XLSX reports and JSON/CSV stage or business-audit data from the
  selected station. Fetch with credentials, handle error JSON before saving,
  and check the response content type. Use the downloadable filename when
  exposed, or an application filename derived from the selected report.
- Manage grants under the selected station. Platform administrators verify
  legacy ownership and explicitly attach the station and its users to an
  organisation. Station owners review station-scoped security events.
  Platform audit and monitoring require a platform administrator.

## UI states and recovery

| State | Display and action |
| --- | --- |
| Missing or overdue | Show the trading date and stage, with the server deadline and overdue flag. Start or resume a draft where permitted. |
| Draft or correction | Keep the official revision visible. Retain local edits when a request fails and refetch before retry. |
| Submitted | Show the official facts, even if calculation or notification is pending or failed. |
| Pending or failed | Use the calculation obligation, outbox or result status and reason. Retry the failed step where authorised. |
| Partial or unavailable | Display known values and coverage. Preserve null, missing and zero as distinct values. |
| Stale or historical | Label the snapshot and its source revisions. Use the current server result only for current totals. |
| Closed period | Disable new submissions, corrections, recalculation and banking publication where the period is known closed. Direct writes return 409. Range results can report `blocked_closed_period`; obligations remain visible with `period_closed` and can be retried after reopening. |
| Access revoked | Clear station-specific data and re-fetch identity and grants. |
| Evidence 409 or 503 | Show integrity failure or temporary storage outage. Offer recovery to permitted users with the original file. |
| Audit degraded | Preserve a successful committed mutation. Keep the request ID for support and refetch its record before trying again. |
