#!/usr/bin/env bash
# One-time setup: installs dependencies, creates the database and loads demo data.
set -euo pipefail
export DJANGO_DEBUG=True   # local development only
cd "$(dirname "$0")"

# The frontend lives in its own repository. The copy in ./frontend is obsolete.
find_frontend() {
  local dir
  for dir in "${FRONTEND_DIR:-}" ../frontend ../petrol-station-frontend; do
    if [ -n "$dir" ] && [ -f "$dir/src/Workspace.jsx" ]; then (cd "$dir" && pwd); return; fi
  done
  echo "Frontend not found. Clone petrol-station-frontend beside this repository, or set FRONTEND_DIR." >&2
  return 1
}
FRONTEND="$(find_frontend)"

need() { command -v "$1" >/dev/null 2>&1 || { echo "Missing '$1'. $2"; exit 1; }; }
need uv  "Install it from https://docs.astral.sh/uv/ (brew install uv)"
need npm "Install Node.js from https://nodejs.org"

echo "==> Backend: installing dependencies"
(cd backend && uv sync)

echo "==> Backend: migrating database"
(cd backend && uv run python manage.py migrate --noinput)

echo "==> Backend: loading demo data"
(cd backend && uv run python manage.py seed_demo)

echo "==> Frontend: installing dependencies"
(cd "$FRONTEND" && npm ci)

echo
echo "Setup complete. Start everything with:  ./dev.sh"
