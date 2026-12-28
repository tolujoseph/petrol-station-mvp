# Petrol Station MVP

Django REST backend (`backend/`). The React frontend is a separate repository, `petrol-station-frontend`:
clone it beside this one as `frontend` or `petrol-station-frontend`, or set `FRONTEND_DIR`.

> **`frontend/` in this repository is obsolete.** It predates the current API and is not maintained, started or tested.

## Quick start

Requirements: [uv](https://docs.astral.sh/uv/) (it installs Python 3.14 for you) and Node.js.

```bash
./dev.sh
```

On first run this installs dependencies, creates the SQLite database and loads demo data, then starts both servers.
To run the setup step alone: `./setup.sh`.

- App: http://localhost:5173
- Django admin: http://localhost:8000/admin/ (the port moves up automatically if 8000 is taken; `dev.sh` prints the real one)

Open the app and sign in with one of the demo accounts below.

## Demo logins

Created by `python manage.py seed_demo` (also adds product prices, reconciliation settings and 14 days of reconciled history; `--days 0` skips the history) (password `demo12345`, override with `DEMO_PASSWORD`):

| User | Role |
|---|---|
| `manager` | Manager (daily entry form) |
| `owner` | Owner |
| `admin` | Manager + Django admin access |

Demo data is for local development only. See `backend/API.md` for the API.

## Tests

```bash
cd backend
DJANGO_DEBUG=True uv run --locked python manage.py test daily_ops
```

SQLite skips the PostgreSQL-only tests. Run the suite on PostgreSQL before a release: `.github/workflows/tests.yml` shows the settings and runs both.
See `docs/OMESH_IMPROVEMENT_PROGRESS.md` for current status and `docs/OMESH_ENGINEERING_DECISIONS.md` for decisions.
