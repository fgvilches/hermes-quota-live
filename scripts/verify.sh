#!/usr/bin/env bash
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"

# The backend tests need FastAPI, which ships inside Hermes' own venv, not the
# system python. Pick the first interpreter that can import it.
has_fastapi() { [ -x "$1" ] && "$1" -c 'import fastapi' >/dev/null 2>&1; }

candidates=()
[ -n "${HERMES_PYTHON:-}" ] && candidates+=("$HERMES_PYTHON")
candidates+=(
  "$HOME_DIR/hermes-agent/.venv/bin/python"
  "$HOME_DIR/hermes-agent/venv/bin/python"
  "/Applications/Hermes Agent.app/Contents/Resources/agent-payload/venv/bin/python"
)
if HERMES_BIN="$(command -v hermes 2>/dev/null)"; then
  # The hermes launcher's shebang names the venv python it runs with.
  shebang="$(head -n 1 "$HERMES_BIN" 2>/dev/null | sed -n 's/^#![[:space:]]*//p')"
  [ -n "$shebang" ] && candidates+=("${shebang%% *}")
  candidates+=("$(dirname "$HERMES_BIN")/python" "$(dirname "$HERMES_BIN")/../venv/bin/python")
fi
candidates+=("$(command -v python3 || true)")

PY=""
for c in "${candidates[@]}"; do
  if has_fastapi "$c"; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  PY="python3"
  echo "warning: no python with fastapi found; backend endpoint tests will be skipped." >&2
  echo "         set HERMES_PYTHON to Hermes' venv python to run them." >&2
fi
echo "Using $PY"

cd "$REPO"
"$PY" -m unittest discover -s tests -v
node --check desktop/plugin.js
if command -v hermes >/dev/null 2>&1; then
  hermes plugins doctor "$REPO" --ci
fi
