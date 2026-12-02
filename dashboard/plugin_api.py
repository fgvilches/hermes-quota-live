"""hermes-quota backend: real provider quota cards plus Hermes usage analytics.

Mounted by Hermes at /api/plugins/hermes-quota/ (dashboard/manifest.json declares
``api: plugin_api.py`` and the module exposes a FastAPI ``router``).

Sources, in priority order:
  * direct provider APIs (DeepSeek, OpenCode Go, OpenRouter, GitHub Copilot,
    Z.ai, plus the subscription providers Claude/Anthropic, Claude DirectSDK,
    Gemini and Antigravity, which run through Hermes' own account-usage hooks)
    using the active profile's secret scope — the only source of quota cards;
  * opencode-quota-gui (OQG) on 127.0.0.1:4144, opt-in only (it requires
    OpenCode >=2.0.16 and cannot serve real quota with older CLIs);
  * the active profile's ~/.hermes/state.db (read-only SQLite) for real usage
    analytics/models.

Only providers with a credential AND enabled in the panel settings are probed;
a provider the API answers with "no plan/no subscription" is hidden unless the
user explicitly keeps it (``shown`` in the prefs file). No credential value is
read, forwarded or logged, and no value is fabricated.
"""

from __future__ import annotations

import re
import json
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from fastapi import APIRouter, Body, Query

router = APIRouter()

PLUGIN_ID = "hermes-quota"
OQG_BASE_URL = "http://127.0.0.1:4144"
OQG_TIMEOUT = 1.5  # hard ceiling: never block the renderer for more than 2s
# The upstream GUI needs OpenCode >=2.0.16. Without it, 4144 can never return
# real quota; probing it on every refresh only produces URLError noise in the
# panel. Enable explicitly with HERMES_QUOTA_OQG=1 when that server is real.
OQG_ENABLED = os.environ.get("HERMES_QUOTA_OQG", "").strip().lower() in {"1", "true", "yes"}
CACHE_TTL_SECONDS = 5.0
RANGE_KEYS = ("24h", "7d", "30d", "lifetime")
RANGE_SECONDS = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "lifetime": None}

NO_QUOTA_NOTE = (
    "No quota cards: no enabled provider with a credential answered. Add a key in "
    "Hermes' .env or pick the services you actually have with the gear icon; usage "
    "and analytics shown come from ~/.hermes/state.db."
)
DB_NOTE = "Usage/analytics read from ~/.hermes/state.db (real local session data)."
CACHE_WRITE_NOTE = "totalTokens includes cache_write_tokens; the contract does not expose that category separately."
UTC_NOTE = "Daily dates are grouped in UTC."
NO_API_EQUIV_NOTE = "apiEquivalent unavailable without the opencode-quota-gui pricing engine."

#: Fallback when the sibling adapters module cannot be imported (isolated tests).
FALLBACK_PROVIDERS = (
    ("deepseek", "DeepSeek"),
    ("xiaomi", "Xiaomi MiMo"),
    ("opencode-go", "OpenCode Go"),
    ("openrouter", "OpenRouter"),
    ("copilot", "GitHub Copilot"),
    ("zai", "Z.ai GLM"),
    ("anthropic", "Claude (Anthropic)"),
    ("claude-subscription-directsdk-experimental", "Claude DirectSDK"),
    ("gemini", "Gemini"),
    ("antigravity", "Antigravity"),
)
#: Panel settings: which providers the user keeps. ``hidden`` is never probed;
#: ``shown`` keeps a provider whose API answered "no plan/no subscription".
PREFS_FILENAME = "quota-live-prefs.json"
MAX_PREFS_IDS = 32

#: Test seam. When set, this callable replaces urllib.request.urlopen.
DEFAULT_OPENER: Optional[Callable[..., Any]] = None
_CACHE: Dict[str, Any] = {"key": None, "data": None, "expires": 0.0}


# --- small helpers ---------------------------------------------------------

def normalize_range(value: Optional[str]) -> str:
    """Return a supported range key, defaulting to 7d for anything else."""
    return value if value in RANGE_KEYS else "7d"


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _number(value: Any) -> Optional[float]:
    """Numeric JSON value (bools excluded), or None. Keeps integers integral."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return int(value) if float(value).is_integer() else value


def _text(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _iso_date_from_ms(value: Any) -> Optional[str]:
    ms = _number(value)
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _iso_date_from_s(value: Any) -> Optional[str]:
    seconds = _number(value)
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _err_text(exc: BaseException) -> str:
    message = " ".join(str(exc).split())
    return "%s: %s" % (type(exc).__name__, message[:160])


def hermes_home() -> Path:
    """Follow the active Hermes profile, not the process launch environment."""
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except ImportError:  # isolated unit tests outside the Hermes runtime
        return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def state_db_path() -> Path:
    return hermes_home() / "state.db"


def call_with_profile_secrets(callback: Callable[[], Any]) -> Any:
    """Run a credential-reading callback under the active profile's secret scope.

    Plugin API routes are served outside a conversation turn, so no per-turn
    scope is installed and ``get_secret`` would only see ``os.environ`` (the
    profile's ``.env`` keys are not there). Install the profile's own scope for
    the duration of the call and restore it afterwards. No credential file is
    read here: the scope builder is Hermes' own, profile-aware API.
    """
    try:
        from agent.secret_scope import (
            build_profile_secret_scope,
            current_secret_scope,
            reset_secret_scope,
            set_secret_scope,
        )
    except Exception:  # runtime without the scope module (e.g. isolated tests)
        return callback()
    try:
        if current_secret_scope() is not None:
            return callback()
    except Exception:
        # The scope module imports but its backend is broken in this process
        # (e.g. a gateway-only module missing outside the host): run the
        # callback unscooped rather than losing the whole direct-quota pass.
        return callback()
    token = None
    try:
        token = set_secret_scope(build_profile_secret_scope(hermes_home()))
    except Exception:
        token = None
    try:
        return callback()
    finally:
        if token is not None:
            try:
                reset_secret_scope(token)
            except Exception:
                pass


def invalidate_cache() -> None:
    _CACHE.update(key=None, data=None, expires=0.0)


# --- provider registry + panel settings ------------------------------------

def adapters_module() -> Any:
    """Import the sibling adapters module (package-relative, then path fallback)."""
    try:
        from . import quota_adapters as module

        return module
    except Exception:
        import importlib
        import sys

        path = str(Path(__file__).resolve().parent)
        if path not in sys.path:
            sys.path.insert(0, path)
        return importlib.import_module("quota_adapters")


def known_providers() -> List[Tuple[str, str]]:
    """(id, label) for every provider this build knows, adapters first."""
    try:
        return [(entry["id"], entry["label"]) for entry in adapters_module().PROVIDERS]
    except Exception:
        return list(FALLBACK_PROVIDERS)


def prefs_path() -> Path:
    return hermes_home() / PREFS_FILENAME


_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def reported_provider_ids() -> List[str]:
    """Slugs of the Hermes-reported providers the gear lists (no adapter here)."""
    try:
        return [slug for slug, _ in adapters_module().reported_providers()]
    except Exception:
        return []


def _clean_ids(values: Any, *, stored: bool = False) -> List[str]:
    """Keep only provider ids we can stand behind; anything else is dropped.

    On save an id must be a provider this build knows or one Hermes currently
    reports usage for. On load (``stored``) any well-formed slug is kept, so
    unchecking a Hermes-reported provider survives a poll where its plugin
    happens not to be loaded.
    """
    known = {provider_id for provider_id, _ in known_providers()} | set(reported_provider_ids())
    if not isinstance(values, list):
        return []
    return sorted({
        value for value in values
        if isinstance(value, str) and (value in known or (stored and _SLUG_RE.match(value)))
    })[:MAX_PREFS_IDS]


def load_prefs() -> Dict[str, List[str]]:
    """Panel settings for this profile. Unreadable/invalid files mean defaults."""
    data: Dict[str, List[str]] = {"hidden": [], "shown": []}
    try:
        raw = json.loads(prefs_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return data
    if isinstance(raw, dict):
        data["hidden"] = _clean_ids(raw.get("hidden"), stored=True)
        data["shown"] = [pid for pid in _clean_ids(raw.get("shown"), stored=True) if pid not in data["hidden"]]
    return data


def save_prefs(payload: Mapping[str, Any]) -> Dict[str, List[str]]:
    """Persist the selection atomically. ``hidden`` always wins over ``shown``."""
    hidden = _clean_ids(payload.get("hidden"))
    shown = [pid for pid in _clean_ids(payload.get("shown")) if pid not in hidden]
    data = {"hidden": hidden, "shown": shown}
    path = prefs_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass
    return data


def load_direct_quota(enabled_ids: List[str], hidden_ids: Optional[List[str]] = None) -> Tuple[List[Dict[str, Any]], List[str], List[Dict[str, Any]]]:
    """Cards, notes and per-provider credential state, all in one secret scope.

    Must run inside :func:`call_with_profile_secrets`: both the fetches and the
    credential presence checks read the profile's secret mapping.
    """
    module = adapters_module()
    cards, notes = module.collect_direct_cards(enabled=enabled_ids, hidden=hidden_ids or [])
    return cards, notes, module.provider_status()


def provider_rows(
    status_rows: List[Dict[str, Any]],
    cards: List[Dict[str, Any]],
    prefs: Mapping[str, List[str]],
    notes: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Merge credential state, last answer and the panel selection per provider."""
    hidden = set(prefs.get("hidden") or [])
    shown = set(prefs.get("shown") or [])
    card_by_provider = {str(card.get("provider")): card for card in cards}
    label_to_id = {
        (str(row.get("label")) if row.get("label") else str(row.get("id"))): str(row.get("id"))
        for row in status_rows
    }
    failures: Dict[str, str] = {}
    for note in notes or []:
        label, sep, detail = str(note).partition(": ")
        if not sep:
            continue
        provider_id = label_to_id.get(label)
        if provider_id and provider_id not in card_by_provider:
            failures.setdefault(provider_id, "probe failed (%s)" % detail[:120])
    rows: List[Dict[str, Any]] = []
    for status in status_rows:
        provider_id = _text(status.get("id"))
        if not provider_id:
            continue
        entry: Dict[str, Any] = {
            "id": provider_id,
            "label": _text(status.get("label")) or provider_id,
            "env": list(status.get("env") or []),
            "hasCredential": bool(status.get("hasCredential")),
            "enabled": provider_id not in hidden,
            "forced": provider_id in shown,
        }
        reason = _text(status.get("reason"))
        if reason:
            entry["reason"] = reason
        card = card_by_provider.get(provider_id)
        if card is not None:
            entry["active"] = card.get("active") is not False
            detail = _text(card.get("error"))
            if detail:
                entry["detail"] = detail[:200]
        elif provider_id in failures:
            entry["active"] = False
            entry["detail"] = failures[provider_id]
        elif not entry["hasCredential"]:
            entry["active"] = False
            entry["detail"] = "no credential (%s)" % (", ".join(entry["env"]) or "unset")
        rows.append(entry)
    return rows


# --- OQG transport ---------------------------------------------------------

def fetch_json(
    path: str,
    params: Optional[Mapping[str, str]] = None,
    *,
    base_url: str = OQG_BASE_URL,
    timeout: float = OQG_TIMEOUT,
    opener: Optional[Callable[..., Any]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """GET one OQG JSON endpoint. Never raises; returns (payload, error)."""
    url = base_url.rstrip("/") + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with (opener or DEFAULT_OPENER or urllib.request.urlopen)(request, timeout=timeout) as response:
            raw = response.read()
        payload = json.loads(raw.decode("utf-8")) if isinstance(raw, bytes) else json.loads(raw)
    except Exception as exc:  # URLError, timeout, bad JSON, mocked failures
        return None, "%s %s" % (path, _err_text(exc))
    if not isinstance(payload, dict):
        return None, "%s: respuesta JSON no es un objeto" % path
    return payload, None


# --- OQG -> contract mapping ----------------------------------------------

def _identity_id(value: Any) -> Optional[str]:
    if not isinstance(value, dict):
        return None
    if value.get("kind") == "known":
        return _text(value.get("id"))
    return None


def _costed_tokens(value: Any) -> Dict[str, Any]:
    """Copy only the additive token fields that the contract exposes."""
    source = value if isinstance(value, dict) else {}
    result: Dict[str, Any] = {}
    for key in ("total", "input", "output", "cacheRead", "reasoning"):
        parsed = _number(source.get(key))
        if parsed is not None:
            result[key] = parsed
    api = _number(source.get("apiEquivalentCostUsd"))
    if api is not None:
        result["apiEquivalent"] = api
    return result


def _is_quota_window(row: Mapping[str, Any]) -> bool:
    """Rows with a quota window measurement or a quota/rate-limit result."""
    if row.get("resultType") in ("quota", "rate_limit"):
        return True
    if row.get("kind") in (
        "aggregate", "rpm", "hour", "five_hour", "day", "week", "month", "year", "mcp", "code_review"
    ):
        return True
    return any(k in row for k in ("percentRemaining", "percentUsed", "resetAtIso", "quantity"))


def map_quota_cards(quota: Mapping[str, Any]) -> List[Dict[str, Any]]:
    providers = quota.get("providers") if isinstance(quota.get("providers"), dict) else {}
    raw_cards = providers.get("cards") if isinstance(providers.get("cards"), list) else []
    cards: List[Dict[str, Any]] = []
    for raw in raw_cards:
        if not isinstance(raw, dict):
            continue
        provider = _text(raw.get("providerId")) or "unknown"
        card: Dict[str, Any] = {
            "id": _text(raw.get("cardId")) or provider,
            "provider": provider,
            "label": _text(raw.get("providerLabel")) or provider,
            "active": not bool(raw.get("stale")),
            "windows": [],
        }
        account = _text(raw.get("accountLabel"))
        plan = _text(raw.get("planLabel"))
        if account:
            card["account"] = account
        if plan:
            card["plan"] = plan
        errors = []
        for entry in raw.get("errors") if isinstance(raw.get("errors"), list) else []:
            message = _text(entry.get("message")) if isinstance(entry, dict) else None
            if message:
                errors.append(message[:300])
        if errors:
            card["error"] = " | ".join(errors[:5])

        for row in raw.get("rows") if isinstance(raw.get("rows"), list) else []:
            if not isinstance(row, dict) or not _is_quota_window(row):
                continue
            window: Dict[str, Any] = {
                "id": _text(row.get("rowId")) or _text(row.get("label")) or "row",
                "label": _text(row.get("label")) or _text(row.get("kind")) or "window",
            }
            remaining = _number(row.get("percentRemaining"))
            used = _number(row.get("percentUsed"))
            if remaining is not None:
                window["remainingPct"] = remaining
            if used is not None:
                window["used"] = used
            if remaining is not None or used is not None:
                window["limit"] = 100  # percentages are on a 0..100 scale
                window["unit"] = "percent"
            else:
                quantity = row.get("quantity")
                if isinstance(quantity, dict):
                    unit = quantity.get("unit")
                    if isinstance(unit, dict):
                        symbol = (
                            _text(unit.get("unit")) or _text(unit.get("code")) or _text(unit.get("symbol"))
                        )
                        if symbol:
                            window["unit"] = symbol
                    decimal = _text(quantity.get("decimal"))
                    if decimal:
                        window["used"] = decimal  # already formatted by OQG
            reset = _text(row.get("resetAtIso"))
            if reset:
                window["resetAt"] = reset
            status = (
                _text(row.get("resultType"))
                or _text(row.get("kind"))
                or _text(row.get("value"))
                or _text(row.get("countdown"))
            )
            if status:
                window["status"] = status
            card["windows"].append(window)
        cards.append(card)
    return cards


def map_analytics(home: Mapping[str, Any], range_key: str) -> Dict[str, Any]:
    usage = home.get("usage") if isinstance(home.get("usage"), dict) else {}
    tokens = _costed_tokens(usage.get("totals"))
    analytics: Dict[str, Any] = {
        "range": range_key,  # always the range the caller asked for
        "totalTokens": tokens.get("total", 0),
        "cacheRead": tokens.get("cacheRead", 0),
        "input": tokens.get("input", 0),
        "reasoning": tokens.get("reasoning", 0),
        "output": tokens.get("output", 0),
        "daily": [],
        "projects": [],
    }
    if "apiEquivalent" in tokens:
        analytics["apiEquivalent"] = tokens["apiEquivalent"]

    by_date: Dict[str, float] = {}
    for bucket in usage.get("buckets") if isinstance(usage.get("buckets"), list) else []:
        if not isinstance(bucket, dict):
            continue
        date = _iso_date_from_ms(bucket.get("startMs"))
        if date is None:
            continue
        bucket_tokens = _costed_tokens(bucket.get("tokens"))
        by_date[date] = by_date.get(date, 0) + bucket_tokens.get("total", 0)
    analytics["daily"] = [{"date": date, "tokens": total} for date, total in sorted(by_date.items())]

    for project in home.get("projects") if isinstance(home.get("projects"), list) else []:
        if not isinstance(project, dict):
            continue
        project_id = _text(project.get("projectId"))
        if project_id is None:
            continue
        project_tokens = _costed_tokens(project.get("tokens"))
        analytics["projects"].append({
            "id": project_id,
            "label": _text(project.get("name")) or project_id,
            "tokens": project_tokens.get("total", 0),
            "sessions": _number(project.get("rootSessionCount")) or 0,
        })
    return analytics


def map_models(group: Mapping[str, Any], range_key: str) -> List[Dict[str, Any]]:
    dimension = group.get("dimension")
    rows = group.get("rows") if isinstance(group.get("rows"), list) else []
    models: List[Dict[str, Any]] = []

    def add(model: str, provider: str, raw_tokens: Any) -> None:
        tokens = _costed_tokens(raw_tokens)
        entry: Dict[str, Any] = {
            "provider": provider,
            "model": model,
            "tokens": tokens.get("total", 0),
            "input": tokens.get("input", 0),
            "output": tokens.get("output", 0),
            "cacheRead": tokens.get("cacheRead", 0),
            "reasoning": tokens.get("reasoning", 0),
        }
        if "apiEquivalent" in tokens:
            entry["apiEquivalent"] = tokens["apiEquivalent"]
        models.append(entry)

    for row in rows:
        if not isinstance(row, dict):
            continue
        parent_id = _identity_id(row.get("identity")) or "unknown"
        children = [c for c in row.get("children") if isinstance(c, dict)] if isinstance(row.get("children"), list) else []
        if dimension == "provider":
            for child in children:
                model_id = _identity_id(child.get("identity"))
                if model_id:
                    add(model_id, parent_id, child.get("tokens"))
        else:
            provider = "unknown"
            for child in children:
                candidate = _identity_id(child.get("identity"))
                if candidate:
                    provider = candidate
                    break
            add(parent_id, provider, row.get("tokens"))
    models.sort(key=lambda item: item["tokens"], reverse=True)
    return models


# --- Hermes state.db mapping (fallback) ------------------------------------

def _empty_analytics(range_key: str) -> Dict[str, Any]:
    return {
        "range": range_key,
        "totalTokens": 0,
        "cacheRead": 0,
        "input": 0,
        "reasoning": 0,
        "output": 0,
        "daily": [],
        "projects": [],
    }


def read_hermes_usage(
    db_path: Optional[Path] = None,
    range_key: str = "7d",
    now_s: Optional[float] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """Read real local usage from state.db; returns (analytics, models, cards, notes).

    Read-only URI connection, no writes, no credentials. Missing/corrupt DB or
    schema yields an empty dataset plus an explanatory note instead of raising.
    ``cards`` is always empty: local usage is not a quota, and a placeholder card
    would be exactly the noise this panel removes.
    """
    range_key = normalize_range(range_key)
    analytics = _empty_analytics(range_key)
    notes: List[str] = []
    path = Path(db_path) if db_path is not None else state_db_path()
    if not path.is_file():
        return analytics, [], [], ["%s not found; empty analytics." % path]
    now_s = time.time() if now_s is None else now_s
    window = RANGE_SECONDS[range_key]
    since_s = None if window is None else now_s - window

    try:
        conn = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(str(path)), uri=True, timeout=2)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT u.session_id, u.model, u.billing_provider, u.last_seen, "
                "u.api_call_count, u.input_tokens, u.output_tokens, u.cache_read_tokens, "
                "u.cache_write_tokens, u.reasoning_tokens, "
                "s.cwd, s.git_repo_root, s.display_name, s.title, "
                "s.billing_provider AS session_billing_provider "
                "FROM session_model_usage u LEFT JOIN sessions s ON s.id = u.session_id"
            ).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        return analytics, [], [], ["state.db unreadable (%s); empty analytics." % _err_text(exc)]

    day_tokens: Dict[str, float] = {}
    models: Dict[Tuple[str, str], Dict[str, Any]] = {}
    projects: Dict[str, Dict[str, Any]] = {}
    providers = set()
    totals = dict(input=0, output=0, cacheRead=0, reasoning=0, cacheWrite=0)

    for row in rows:
        seen = row["last_seen"]
        if since_s is not None:
            if seen is None:
                continue
            try:
                if float(seen) < since_s:
                    continue
            except (TypeError, ValueError):
                continue
        input_tokens = int(row["input_tokens"] or 0)
        output_tokens = int(row["output_tokens"] or 0)
        cache_read = int(row["cache_read_tokens"] or 0)
        cache_write = int(row["cache_write_tokens"] or 0)
        reasoning = int(row["reasoning_tokens"] or 0)
        total = input_tokens + output_tokens + cache_read + cache_write + reasoning
        for key, value in (
            ("input", input_tokens), ("output", output_tokens), ("cacheRead", cache_read),
            ("reasoning", reasoning), ("cacheWrite", cache_write),
        ):
            totals[key] += value

        day = _iso_date_from_s(seen)
        if day:
            day_tokens[day] = day_tokens.get(day, 0) + total

        provider = (
            _text(row["billing_provider"]) or _text(row["session_billing_provider"]) or "unknown"
        )
        model = _text(row["model"]) or "unknown"
        providers.add(provider)
        key = (provider, model)
        bucket = models.setdefault(key, {
            "provider": provider, "model": model, "tokens": 0, "input": 0,
            "output": 0, "cacheRead": 0, "reasoning": 0,
        })
        bucket["tokens"] += total
        bucket["input"] += input_tokens
        bucket["output"] += output_tokens
        bucket["cacheRead"] += cache_read
        bucket["reasoning"] += reasoning

        root = _text(row["git_repo_root"]) or _text(row["cwd"])
        label = (Path(root).name if root else _text(row["display_name"]) or _text(row["title"])) or "desconocido"
        project_id = root or label
        project = projects.setdefault(project_id, {"id": project_id, "label": label, "tokens": 0, "sessions": set()})
        project["tokens"] += total
        if row["session_id"]:
            project["sessions"].add(row["session_id"])

    analytics.update({
        "totalTokens": sum(totals.values()),
        "cacheRead": totals["cacheRead"],
        "input": totals["input"],
        "reasoning": totals["reasoning"],
        "output": totals["output"],
        "daily": [{"date": date, "tokens": tokens} for date, tokens in sorted(day_tokens.items())],
        "projects": [
            {"id": p["id"], "label": p["label"], "tokens": p["tokens"], "sessions": len(p["sessions"])}
            for p in sorted(projects.values(), key=lambda item: item["tokens"], reverse=True)
        ],
    })
    model_rows = sorted(models.values(), key=lambda item: item["tokens"], reverse=True)
    notes = [DB_NOTE, CACHE_WRITE_NOTE, UTC_NOTE, NO_API_EQUIV_NOTE]
    return analytics, model_rows, [], notes


def _degraded_cards(providers: List[str]) -> List[Dict[str, Any]]:
    """Explicitly labelled placeholder cards — no quota numbers without a source."""
    names = list(providers) or ["unknown"]
    return [{
        "id": "hermes-noquota-%d" % index,
        "provider": provider,
        "label": "%s — no quota source" % provider,
        "active": False,
        "windows": [{"id": "sinfuente", "label": "Quota", "status": "no quota source"}],
    } for index, provider in enumerate(names)]


# --- snapshot composition --------------------------------------------------

def build_snapshot(
    range_key: str = "7d",
    *,
    force: bool = False,
    base_url: str = OQG_BASE_URL,
    timeout: float = OQG_TIMEOUT,
    opener: Optional[Callable[..., Any]] = None,
    db_path: Optional[Path] = None,
    direct_fetcher: Optional[Callable[[], Tuple[List[Dict[str, Any]], List[str]]]] = None,
) -> Dict[str, Any]:
    """Build the contract snapshot. Any partial failure degrades cleanly."""
    range_key = normalize_range(range_key)
    cache_key = "%s|%s" % (range_key, base_url)
    now = time.monotonic()
    if not force and _CACHE["key"] == cache_key and _CACHE["expires"] > now:
        return _CACHE["data"]

    errors: List[str] = []
    # Production skips the dead loopback GUI: an injected opener (tests) or an
    # explicit opt-in is the only reason to dial 127.0.0.1:4144.
    probe_opencode = bool(base_url) and (opener is not None or DEFAULT_OPENER is not None or OQG_ENABLED)
    if probe_opencode:
        kwargs = {"base_url": base_url, "timeout": min(float(timeout), 2.0), "opener": opener}
        health, health_error = fetch_json("/api/v1/health", **kwargs)
        quota, quota_error = fetch_json("/api/v1/quota", **kwargs)
        home, home_error = fetch_json("/api/v1/home", {"range": range_key}, **kwargs)
        models_payload, models_error = fetch_json("/api/v1/models", {"range": range_key}, **kwargs)
    else:
        health = quota = home = models_payload = None
        health_error = quota_error = home_error = models_error = None
    for error in (health_error, quota_error, home_error, models_error):
        if error:
            errors.append(error)

    version = _text(health.get("version")) if health and health.get("version") else None
    connected = health is not None or quota is not None or home is not None or models_payload is not None
    if health is not None and quota is not None and home is not None and models_payload is not None:
        source = "opencode"
    elif connected:
        source = "mixed"
    else:
        source = "hermes"

    opencode: Dict[str, Any] = {"connected": connected, "enabled": probe_opencode}
    if version:
        opencode["version"] = version
    if errors:
        opencode["error"] = " | ".join(errors[:4])[:600]

    prefs = load_prefs()
    hidden = set(prefs["hidden"])
    shown = set(prefs["shown"])
    enabled_ids = [provider_id for provider_id, _ in known_providers() if provider_id not in hidden]

    status_rows: List[Dict[str, Any]] = []
    if direct_fetcher is not None:
        result = direct_fetcher()
        direct_cards, direct_notes = list(result[0]), list(result[1])
        status_rows = list(result[2]) if len(result) > 2 else []
    elif opener is None:  # production: use the credentials Hermes already stores
        try:
            direct_cards, direct_notes, status_rows = call_with_profile_secrets(
                lambda: load_direct_quota(enabled_ids, sorted(hidden))
            )
        except Exception as exc:
            direct_cards, direct_notes = [], ["Direct quota: %s" % type(exc).__name__]
            status_rows = [
                {"id": provider_id, "label": label, "env": [], "hasCredential": False}
                for provider_id, label in known_providers()
            ]
    else:  # offline tests inject their own opener; never call live provider APIs
        direct_cards, direct_notes = [], []

    # "Show only what I have": a card the API answered with no plan / no
    # subscription is dropped unless the user forced it in the settings.
    answered = list(direct_cards)
    direct_cards = [
        card
        for card in direct_cards
        if str(card.get("provider")) not in hidden
        and (card.get("active") is not False or str(card.get("provider")) in shown)
    ]
    notes: List[str] = [note for note in direct_notes if not note.startswith("Direct provider quota:")]
    if direct_cards:
        notes.insert(0, "Direct provider quota: %s." % ", ".join(str(card.get("label")) for card in direct_cards))
    providers = provider_rows(status_rows, answered, prefs, notes)
    # A single read-only DB query fills exactly the pieces OQG did not provide.
    needs_db = quota is None or home is None or models_payload is None
    if needs_db:
        hermes_analytics, hermes_models, _hermes_cards, hermes_notes = read_hermes_usage(db_path, range_key)
        notes.extend(hermes_notes)

    cards: List[Dict[str, Any]] = map_quota_cards(quota) if quota is not None else []
    if direct_cards:
        direct_providers = {str(card.get("provider")) for card in direct_cards}
        cards = list(direct_cards) + [
            card for card in cards if str(card.get("provider")) not in direct_providers
        ]
        source = "mixed"
    if not cards:
        notes.append(NO_QUOTA_NOTE)

    analytics = map_analytics(home, range_key) if home is not None else hermes_analytics
    models = map_models(models_payload, range_key) if models_payload is not None else hermes_models

    # De-duplicate notes without changing their order.
    seen_notes = set()
    notes = [n for n in notes if not (n in seen_notes or seen_notes.add(n))]

    snapshot = {
        "generatedAt": _iso_now(),
        "source": source,
        "opencode": opencode,
        "quota": {"cards": cards},
        "providers": providers,
        "prefs": prefs,
        "analytics": analytics,
        "models": models,
        "notes": notes,
    }
    _CACHE.update(key=cache_key, data=snapshot, expires=time.monotonic() + CACHE_TTL_SECONDS)
    return snapshot


def safe_snapshot(range_key: str, force: bool = False) -> Dict[str, Any]:
    """Endpoint wrapper: a plugin handler must never raise towards the renderer."""
    try:
        return build_snapshot(range_key, force=force)
    except Exception as exc:  # last-resort, still a valid contract payload
        return {
            "generatedAt": _iso_now(),
            "source": "hermes",
            "opencode": {"connected": False, "error": _err_text(exc)},
            "quota": {"cards": []},
            "providers": [],
            "prefs": load_prefs(),
            "analytics": _empty_analytics(normalize_range(range_key)),
            "models": [],
            "notes": [NO_QUOTA_NOTE, "Plugin internal error: %s" % _err_text(exc)],
        }


# --- HTTP routes -----------------------------------------------------------

@router.get("/health")
async def health() -> Dict[str, Any]:
    return {"ok": True, "plugin": PLUGIN_ID, "generatedAt": _iso_now()}


@router.get("/snapshot")
async def snapshot(range: str = Query("7d", description="24h | 7d | 30d | lifetime")) -> Dict[str, Any]:
    return safe_snapshot(range, force=False)


@router.post("/refresh")
async def refresh(payload: Optional[Dict[str, Any]] = Body(None)) -> Dict[str, Any]:
    requested = normalize_range(payload.get("range")) if isinstance(payload, dict) else "7d"
    invalidate_cache()
    return safe_snapshot(requested, force=True)


def providers_payload() -> Dict[str, Any]:
    """Provider list for the pane's settings dialog, with the current selection."""
    try:
        snap = build_snapshot("7d")
        rows = snap.get("providers") or []
    except Exception:
        rows = provider_rows(
            [
                {"id": provider_id, "label": label, "env": [], "hasCredential": False}
                for provider_id, label in known_providers()
            ],
            [],
            load_prefs(),
        )
    prefs = load_prefs()
    return {
        "generatedAt": _iso_now(),
        "providers": rows,
        "hidden": prefs["hidden"],
        "shown": prefs["shown"],
    }


@router.get("/providers")
async def providers() -> Dict[str, Any]:
    return providers_payload()


@router.post("/prefs")
async def update_prefs(payload: Optional[Dict[str, Any]] = Body(None)) -> Dict[str, Any]:
    """Keep only the services the user actually has.

    Body: ``{"hidden": ["zai"], "shown": ["copilot"]}``. Unknown ids are dropped,
    ``hidden`` always wins over ``shown``, and the snapshot cache is invalidated
    so the next read reflects the new selection.
    """
    if isinstance(payload, dict):
        save_prefs(payload)
    invalidate_cache()
    return providers_payload()
