#!/usr/bin/env bash
set -euo pipefail

ID="hermes-quota-live"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"

BACKEND="$HOME_DIR/plugins/$ID"
DESKTOP="$HOME_DIR/desktop-plugins/$ID"

echo "Installing $ID from $REPO"

mkdir -p "$BACKEND/dashboard" "$DESKTOP"

# When the repo lives inside the profile (the usual dev setup) the backend copy
# would be a no-op self-copy; only the desktop bundle has to leave the repo.
if [ "$(cd "$REPO" && pwd -P)" != "$(cd "$BACKEND" && pwd -P)" ]; then
  cp "$REPO/plugin.yaml" "$REPO/__init__.py" "$BACKEND/"
  cp "$REPO"/dashboard/*.json "$REPO"/dashboard/*.py "$BACKEND/dashboard/"
else
  echo "Backend already in place: $BACKEND"
fi

cp "$REPO/desktop/plugin.js" "$DESKTOP/plugin.js"
python3 - "$DESKTOP" "$REPO" <<'PY'
import json, os, sys, time
desktop, repo = sys.argv[1], sys.argv[2]
meta = {
    "package": "hermes-quota-live",
    "source": os.path.join(repo, "desktop"),
    "sourceMtimeMs": time.time() * 1000,
    "repo": "https://github.com/fgvilches/hermes-quota-live",
}
with open(os.path.join(desktop, ".hermes-package.json"), "w", encoding="utf-8") as handle:
    json.dump(meta, handle, indent=2)
    handle.write("\n")
PY

if command -v hermes >/dev/null 2>&1; then
  hermes plugins enable "$ID" || true
else
  echo "hermes CLI not found: enable the plugin manually."
fi

echo "OK. In Hermes Desktop run ⌘K → Reload desktop plugins"
echo "The backend (plugin_api.py) only reloads after 'hermes gateway restart'."
