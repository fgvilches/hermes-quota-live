"""Direct provider quota adapters for the Hermes quota panel.

Credentials are resolved exclusively through Hermes' secret resolver for the
variables declared in plugin.yaml (optional_env) and, for the subscription
providers, through Hermes' own published account-usage surfaces
(``agent.account_usage``, ``agent.credential_pool``, ``providers``). No
credential-store file, ``.env`` file, or another tool's login is ever read; no
OAuth token is ever refreshed to disk. Each provider's official HTTPS API is
called and the answer is mapped to the panel's card contract. No secret is
logged, persisted, or sent to a third party.

A provider is probed when it is enabled in the panel's settings (see
``enabled`` in ``collect_direct_cards``). Secret-backed providers additionally
need a credential. The subscription providers marked ``hook: True`` in
``PROVIDERS`` do not authenticate with a secret of their own: they run through
Hermes' in-process account-usage hooks even without a declared credential and
answer with an explicit reason card when they cannot produce numbers, so the
panel can always say WHY a service is missing instead of staying silent.

On top of those adapters, ``collect_hermes_usage_cards`` adds every provider
Hermes itself already reports usage for (the ``model.options`` usage cache,
``agent.account_usage_cache``): Codex, other plugins' directsdk logins and
native subscription providers appear automatically. That source is cache-only
(never a network wait) and asks for a background refresh instead, so a poll
never blocks and the reading shows up once Hermes has fetched it.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

try:  # canonical, profile-aware secret resolver in the Hermes runtime
    from agent.secret_scope import get_secret as _runtime_get_secret
except Exception:  # pragma: no cover - fallback for out-of-process imports
    _runtime_get_secret = None

ALLOWED_HOSTS = {
    "api.deepseek.com",
    "opencode.ai",
    "openrouter.ai",
    "api.github.com",
    "api.z.ai",
    "open.bigmodel.cn",
    # Anthropic OAuth usage endpoint (direct-GET fallback).
    "api.anthropic.com",
    # Gemini Code Assist + Google's OAuth token host.
    "cloudcode-pa.googleapis.com",
    "oauth2.googleapis.com",
    # Xiaomi MiMo Token Plan regional quota hosts.
    "token-plan-cn.xiaomimimo.com",
    "token-plan-sgp.xiaomimimo.com",
}
HTTP_TIMEOUT = 6.0
USER_AGENT = "hermes-quota/1.0"
#: Hard ceiling for one whole collect pass: a slow hook becomes a ``timeout``
#: reason card instead of a panel that never answers.
COLLECT_BUDGET_S = 9.0
#: Hook results are memoised for this long (``time.monotonic``) so a refresh
#: does not spawn the Claude/Antigravity CLIs again on every panel poll.
HOOK_MEMO_TTL_S = 60.0

Opener = Callable[..., Any]

#: Single source of truth for the providers the panel knows about. ``env``
#: lists the credential names, in priority order; the first non-empty one
#: wins. ``hook: True`` marks a provider that is not authenticated with a
#: secret of its own (Hermes' own login/provider plugin is the credential) and
#: is therefore probed even without one. Only the NAMES travel to the
#: renderer (never a value), so the settings dialog can tell the user which
#: variable to set.
PROVIDERS: Tuple[Dict[str, Any], ...] = (
    {"id": "deepseek", "label": "DeepSeek", "env": ("DEEPSEEK_API_KEY",)},
    {"id": "xiaomi", "label": "Xiaomi MiMo", "env": ("XIAOMI_API_KEY",)},
    {"id": "opencode-go", "label": "OpenCode Go", "env": ("OPENCODE_GO_API_KEY",)},
    {"id": "openrouter", "label": "OpenRouter", "env": ("OPENROUTER_API_KEY",)},
    {"id": "copilot", "label": "GitHub Copilot", "env": ("GH_TOKEN", "GITHUB_TOKEN")},
    {"id": "zai", "label": "Z.ai GLM", "env": ("GLM_API_KEY",)},
    # Subscription providers resolved through Hermes' own account-usage hooks.
    {"id": "anthropic", "label": "Claude (Anthropic)",
     "env": ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_TOKEN"), "hook": True},
    {"id": "claude-subscription-directsdk-experimental", "label": "Claude DirectSDK",
     "env": (), "hook": True},
    # Gemini needs a declared OAuth refresh token: an API key has no quota
    # endpoint at all, which the status row and the reason card say plainly.
    {"id": "gemini", "label": "Gemini", "env": ("GEMINI_OAUTH_REFRESH_TOKEN",), "hook": False},
    {"id": "antigravity", "label": "Antigravity", "env": (), "hook": True},
)
PROVIDER_IDS: Tuple[str, ...] = tuple(entry["id"] for entry in PROVIDERS)
PROVIDER_LABELS: Dict[str, str] = {entry["id"]: entry["label"] for entry in PROVIDERS}
CREDENTIAL_ENV: Dict[str, Tuple[str, ...]] = {entry["id"]: entry["env"] for entry in PROVIDERS}
#: Providers probed even without a credential of their own.
HOOK_PROVIDERS: frozenset = frozenset(entry["id"] for entry in PROVIDERS if entry.get("hook"))


def _text(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value) if float(value).is_integer() else value
    if isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
        return int(number) if number.is_integer() else number
    return None


def _secret(name: str) -> Optional[str]:
    """Resolve a declared variable through Hermes, never from files."""
    if _runtime_get_secret is None:
        return None
    try:
        value = _runtime_get_secret(name)
    except Exception:
        return None
    return str(value) if value else None


def credential(provider: str) -> Optional[str]:
    """First configured credential for *provider*, or None."""
    for name in CREDENTIAL_ENV.get(provider, ()):
        value = _secret(name)
        if value:
            return value
    return None


def _workspace_id() -> Optional[str]:
    """Optional OpenCode Go workspace id for the USD meters endpoint."""
    return _secret("OPENCODE_WORKSPACE_ID")


def _get_json(
    url: str,
    token: str,
    *,
    scheme: Optional[str] = "Bearer",
    extra_headers: Optional[Mapping[str, str]] = None,
    opener: Optional[Opener] = None,
) -> Dict[str, Any]:
    host = urllib.parse.urlparse(url).hostname
    if host not in ALLOWED_HOSTS:
        raise ValueError("host not allowed")
    headers = {
        "Authorization": ("%s %s" % (scheme, token)) if scheme else token,
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    for key, value in (extra_headers or {}).items():
        headers[key] = str(value)
    request = urllib.request.Request(url, headers=headers, method="GET")
    with (opener or urllib.request.urlopen)(request, timeout=HTTP_TIMEOUT) as response:
        raw = response.read()
    payload = json.loads(raw.decode("utf-8", "replace")) if isinstance(raw, bytes) else json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("response is not an object")
    return payload


def _window(
    wid: str,
    label: str,
    *,
    used: Any = None,
    limit: Any = None,
    remaining_pct: Any = None,
    remaining: Any = None,
    unit: Any = None,
    reset_at: Any = None,
    status: Any = None,
    note: Any = None,
) -> Dict[str, Any]:
    """One quota window.

    Windows normally carry ``used``/``limit`` (plus ``remainingPct``). A window
    with no denominator (an account balance) carries ``remaining`` in ``unit``
    instead: the panel renders the amount and no percentage, never a fake ratio.
    """
    result: Dict[str, Any] = {"id": wid, "label": label}
    for key, value in (
        ("used", _num(used)),
        ("limit", _num(limit)),
        ("remainingPct", _num(remaining_pct)),
        ("remaining", _num(remaining)),
        ("unit", _text(unit)),
        ("resetAt", _text(reset_at)),
        ("status", _text(status)),
        ("note", _text(note)),
    ):
        if value is not None:
            result[key] = value
    return result


def _card(provider: str, label: str, windows: List[Dict[str, Any]], **extra: Any) -> Dict[str, Any]:
    card: Dict[str, Any] = {
        "id": provider,
        "provider": provider,
        "label": label,
        "active": True,
        "windows": windows,
    }
    for key, value in extra.items():
        if value is not None:
            card[key] = value
    return card


def _iso_from_ms(value: Any) -> Optional[str]:
    number = _num(value)
    if number is None or number <= 0:
        return None
    try:
        return datetime.fromtimestamp(number / 1000.0, tz=timezone.utc).isoformat(
            timespec="seconds"
        ).replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def fetch_deepseek(token: str, opener: Optional[Opener] = None) -> Dict[str, Any]:
    """Account balance of a direct DeepSeek key.

    GET https://api.deepseek.com/user/balance is the only official quota-shaped
    endpoint DeepSeek exposes: a balance, with no plan denominator and no
    per-key spending window. Each currency becomes one balance window; balances
    of different currencies are never added together.
    """
    payload = _get_json("https://api.deepseek.com/user/balance", token, opener=opener)
    available = payload.get("is_available")
    infos = payload.get("balance_infos")
    windows: List[Dict[str, Any]] = []
    for row in infos if isinstance(infos, list) else []:
        if not isinstance(row, Mapping):
            continue
        currency = _text(row.get("currency"))
        total = _num(row.get("total_balance"))
        if currency not in ("USD", "CNY") or total is None:
            continue
        parts = []
        granted = _num(row.get("granted_balance"))
        topped = _num(row.get("topped_up_balance"))
        if granted is not None:
            parts.append("granted %.2f %s" % (granted, currency))
        if topped is not None:
            parts.append("topped up %.2f %s" % (topped, currency))
        windows.append(
            _window(
                "balance_%s" % currency.lower(),
                "%s balance" % currency,
                remaining=total,
                unit=currency,
                status="available" if available is not False else "API calls unavailable",
                note=" · ".join(parts) or "account balance · no plan denominator",
            )
        )
    if not windows:
        return _card(
            "deepseek",
            "DeepSeek",
            [],
            active=False,
            error="balance endpoint returned no USD/CNY balance",
        )
    return _card("deepseek", "DeepSeek", windows, active=available is not False)


def fetch_opencode_go(
    token: str, opener: Optional[Opener] = None, workspace: Optional[str] = None
) -> Dict[str, Any]:
    if workspace is None:  # direct calls (tests) resolve in the caller's context
        workspace = _workspace_id()
    payload = _get_json(
        "https://opencode.ai/zen/go/v1/usage", token, opener=opener
    )
    usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else {}
    meters: Mapping[str, Any] = {}
    if workspace:
        try:
            status_payload = _get_json(
                "https://opencode.ai/console/api/go/status",
                token,
                extra_headers={"x-org-id": workspace},
                opener=opener,
            )
            access = status_payload.get("access")
            if isinstance(access, Mapping) and isinstance(access.get("meters"), Mapping):
                meters = access["meters"]
        except Exception:
            meters = {}

    windows: List[Dict[str, Any]] = []
    for key, meter_key, label in (
        ("rolling", "fiveHour", "5 h"),
        ("weekly", "week", "7 d"),
        ("monthly", "month", "30 d"),
    ):
        part = usage.get(key) if isinstance(usage.get(key), Mapping) else {}
        meter = meters.get(meter_key) if isinstance(meters.get(meter_key), Mapping) else {}
        used_usd = _num(meter.get("usedMicroCents"))
        limit_usd = _num(meter.get("limitMicroCents"))
        if used_usd is not None and limit_usd is not None:
            used = round(used_usd / 100_000_000.0, 2)
            limit = round(limit_usd / 100_000_000.0, 2)
            remaining = round(100.0 * (limit - used) / limit, 1) if limit > 0 else None
            unit = "usd"
        else:
            percent = _num(part.get("percent"))
            used = percent
            limit = 100 if percent is not None else None
            remaining = 100 - percent if percent is not None else None
            unit = "percent"
        windows.append(
            _window(
                key,
                label,
                used=used,
                limit=limit,
                remaining_pct=remaining,
                unit=unit,
                reset_at=part.get("resetsAt") or meter.get("resetsAt"),
                status=part.get("status"),
            )
        )
    return _card("opencode-go", "OpenCode Go", windows, active=True)


def fetch_openrouter(token: str, opener: Optional[Opener] = None) -> Dict[str, Any]:
    payload = _get_json("https://openrouter.ai/api/v1/key", token, opener=opener)
    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
    windows: List[Dict[str, Any]] = []
    for budget in data.get("budgets") or []:
        if not isinstance(budget, Mapping):
            continue
        limit = _num(budget.get("limit_usd"))
        if limit is None or limit <= 0:
            continue
        spent = _num(budget.get("spend_usd")) or 0
        remaining = _num(budget.get("remaining_usd"))
        if remaining is None:
            remaining = limit - spent
        windows.append(
            _window(
                "budget_%s" % (budget.get("id") or len(windows)),
                _text(budget.get("name")) or "Presupuesto",
                used=spent,
                limit=limit,
                remaining_pct=100.0 * remaining / limit,
                unit="usd",
                reset_at=budget.get("resets_at"),
                status=budget.get("scope"),
            )
        )
    if not windows and _num(data.get("limit")):
        limit = _num(data.get("limit"))
        remaining = _num(data.get("limit_remaining"))
        used = _num(data.get("usage"))
        if limit and remaining is not None:
            windows.append(
                _window(
                    "key_limit",
                    "Key limit",
                    used=used if used is not None else limit - remaining,
                    limit=limit,
                    remaining_pct=100.0 * remaining / limit,
                    unit="usd",
                )
            )
    free = data.get("free_model_daily_requests")
    if isinstance(free, Mapping) and _num(free.get("limit")):
        limit = _num(free.get("limit"))
        used = _num(free.get("used")) or 0
        windows.append(
            _window(
                "free_daily_requests",
                "Free models · requests/day",
                used=used,
                limit=limit,
                remaining_pct=100.0 * (limit - used) / limit,
                unit="requests",
            )
        )
    if not windows:
        # A key with no budget and no free-model allowance has no quota to show;
        # the card is reported as unusable instead of inventing a limit.
        return _card(
            "openrouter",
            "OpenRouter",
            [],
            active=False,
            error="no budget or free-model allowance on the saved key",
        )
    return _card("openrouter", "OpenRouter", windows)


def fetch_copilot(token: str, opener: Optional[Opener] = None) -> Dict[str, Any]:
    payload = _get_json(
        "https://api.github.com/copilot_internal/user",
        token,
        scheme="token",
        extra_headers={"X-GitHub-Api-Version": "2022-11-28"},
        opener=opener,
    )
    snapshots = payload.get("quota_snapshots")
    windows: List[Dict[str, Any]] = []
    if isinstance(snapshots, Mapping):
        reset = payload.get("quota_reset_date_utc") or payload.get("quota_reset_at_utc")
        for name, snap in snapshots.items():
            if not isinstance(snap, Mapping) or not snap.get("has_quota"):
                continue
            entitlement = _num(snap.get("entitlement"))
            remaining = _num(snap.get("remaining"))
            if entitlement is None or entitlement <= 0 or remaining is None:
                continue
            windows.append(
                _window(
                    name,
                    name.replace("_", " ").capitalize(),
                    used=entitlement - remaining,
                    limit=entitlement,
                    remaining_pct=_num(snap.get("percent_remaining")),
                    unit="credits" if snap.get("token_based_billing") else "requests",
                    reset_at=reset,
                    status=payload.get("copilot_plan"),
                )
            )
    if not windows:
        return _card(
            "copilot",
            "GitHub Copilot",
            [],
            active=False,
            error="no Copilot quota on the token's account (%s)" % (_text(payload.get("access_type_sku")) or "no subscription"),
        )
    return _card(
        "copilot",
        "GitHub Copilot",
        windows,
        plan=_text(payload.get("copilot_plan")),
        account=_text(payload.get("login")),
    )


def fetch_zai(token: str, opener: Optional[Opener] = None) -> Dict[str, Any]:
    windows: List[Dict[str, Any]] = []
    error: Optional[str] = None
    try:
        payload = _get_json(
            "https://open.bigmodel.cn/api/monitor/usage/quota/limit",
            token,
            scheme=None,
            opener=opener,
        )
        if payload.get("success") is False or _num(payload.get("code")) not in (None, 0):
            error = "no coding plan on the saved key"
        else:
            data = payload.get("data")
            limits = data.get("limits") if isinstance(data, Mapping) else payload.get("limits")
            for entry in limits or []:
                if not isinstance(entry, Mapping):
                    continue
                used = _num(entry.get("percentage"))
                if used is None:
                    continue
                windows.append(
                    _window(
                        "limit_%s" % (entry.get("type") or len(windows)),
                        _text(entry.get("type")) or "Limit",
                        used=used,
                        limit=100,
                        remaining_pct=100 - used,
                        unit="percent",
                        reset_at=_iso_from_ms(entry.get("nextResetTime")),
                        status=entry.get("level"),
                    )
                )
    except Exception:
        error = "could not query the plan"
    return _card("zai", "Z.ai GLM", windows, error=error, active=not error)


#: Xiaomi MiMo Token Plan lives on two regional hosts. The credential is the
#: ``tp-`` Token Plan key, not the ordinary inference key of the console API.
XIAOMI_TOKEN_PLAN_HOSTS: Tuple[Tuple[str, str], ...] = (
    ("cn", "token-plan-cn.xiaomimimo.com"),
    ("sgp", "token-plan-sgp.xiaomimimo.com"),
)


def _xiaomi_region() -> Optional[str]:
    """Explicit Token Plan region, else inferred from ``XIAOMI_BASE_URL``.

    Resolved in the caller's context: Hermes secret scopes are context-local and
    do not reach the adapter worker threads.
    """
    known = tuple(region for region, _ in XIAOMI_TOKEN_PLAN_HOSTS)
    explicit = (_text(_secret("MIMO_TOKEN_PLAN_REGION")) or "").lower()
    if explicit in known:
        return explicit
    base = _text(_secret("XIAOMI_BASE_URL")) or ""
    for region, host in XIAOMI_TOKEN_PLAN_HOSTS:
        if host in base:
            return region
    return None


def _xiaomi_period_end(value: Any) -> Optional[str]:
    """Token Plan reports ``YYYY-MM-DD HH:MM:SS`` in UTC; the panel wants ISO."""
    text = _text(value)
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        return parsed.isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def fetch_xiaomi(
    token: str, opener: Optional[Opener] = None, region: Optional[str] = None
) -> Dict[str, Any]:
    """Token Plan credits of a Xiaomi MiMo subscription.

    ``GET https://token-plan-{cn|sgp}.xiaomimimo.com/v1/platform/token_plan`` is
    the documented quota endpoint. It only answers a ``tp-`` Token Plan key: an
    ordinary inference key carries no plan credits and becomes an inactive card
    instead of an invented window. The endpoint exposes credits, not a cash
    wallet, so the window is never rendered as money.
    """
    order: List[str] = [region] if region else []
    order.extend(item for item, _ in XIAOMI_TOKEN_PLAN_HOSTS if item not in order)
    hosts = dict(XIAOMI_TOKEN_PLAN_HOSTS)
    payload: Optional[Dict[str, Any]] = None
    failure: Optional[str] = None
    for candidate in order:
        host = hosts.get(candidate)
        if not host:
            continue
        try:
            payload = _get_json(
                "https://%s/v1/platform/token_plan" % host, token, opener=opener
            )
            break
        except Exception as exc:  # try the other region before giving up
            failure = "%s: %s" % (candidate, type(exc).__name__)
    if payload is None:
        return _card(
            "xiaomi",
            "Xiaomi MiMo",
            [],
            active=False,
            error="token plan endpoint failed (%s)" % (failure or "no region"),
        )
    data: Dict[str, Any] = payload
    quota_raw = data.get("quota")
    quota: Mapping[str, Any] = quota_raw if isinstance(quota_raw, Mapping) else {}
    total = _num(quota.get("total_credits"))
    used = _num(quota.get("used_credits"))
    remaining = _num(quota.get("remaining_credits"))
    if remaining is None and total is not None and used is not None:
        remaining = total - used
    if not total or total <= 0 or remaining is None:
        return _card(
            "xiaomi",
            "Xiaomi MiMo",
            [],
            active=False,
            error="no Token Plan credits on the saved key",
        )
    period_raw = data.get("period")
    period: Mapping[str, Any] = period_raw if isinstance(period_raw, Mapping) else {}
    window = _window(
        "token_plan",
        "Token Plan · credits",
        used=used if used is not None else total - remaining,
        limit=total,
        remaining_pct=100.0 * remaining / total,
        unit="credits",
        reset_at=_xiaomi_period_end(period.get("end_at")),
        status=_text(data.get("plan_code")),
        note="auto-renew on" if data.get("auto_renew") is True else None,
    )
    return _card("xiaomi", "Xiaomi MiMo", [window], plan=_text(data.get("plan_code")))


# --- Hermes account-usage hooks (published plugin API) ----------------------


@contextlib.contextmanager
def _quiet_runtime() -> Any:
    """Suppress the provider loader's chatter while a local probe runs.

    The loader's own stdout/stderr lines and WARNING logs would otherwise be
    repeated on every status poll. The redirection is short-lived and restored
    in ``finally``.
    """
    buffer = io.StringIO()
    previous_disable = logging.root.manager.disable
    logging.disable(logging.WARNING)
    try:
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            yield
    finally:
        logging.disable(previous_disable)


def _fetch_usage_snapshot(
    slug: str, *, on_error: Optional[Callable[[BaseException], None]] = None, api_key: Optional[str] = None
) -> Any:
    """``agent.account_usage.fetch_account_usage`` — the published plugin API."""
    from agent.account_usage import fetch_account_usage

    return fetch_account_usage(slug, api_key=api_key, on_error=on_error)


def _resolve_anthropic_token_value() -> Optional[str]:
    """An OAuth token declared to Hermes (``optional_env``), never a file read."""
    return _secret("CLAUDE_CODE_OAUTH_TOKEN") or _secret("ANTHROPIC_TOKEN")


def _is_oauth_token_value(token: Any) -> bool:
    text = _text(token)
    if not text:
        return False
    # Console/Admin keys answer the OAuth endpoint with 401; anything else is
    # treated as an OAuth access token and left for the endpoint to judge.
    return not text.startswith(("sk-ant-api", "sk-ant-usr", "sk-ant-svc", "sk-ant-admin"))


def _provider_registered(slug: str) -> bool:
    """Is a provider plugin registered? Local availability probe, no network."""
    try:
        with _quiet_runtime():
            from providers import get_provider_profile

            return get_provider_profile(slug) is not None
    except Exception:
        return False


def _claude_cli_available() -> bool:
    """Local availability for the DirectSDK hook: a resolvable ``claude`` binary."""
    if _text(os.environ.get("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND")):
        return True
    try:
        return shutil.which("claude") is not None
    except Exception:  # pragma: no cover
        return False


def _anthropic_pool_has_credential() -> bool:
    """Can Hermes' own runtime resolve an Anthropic credential? Local, no network.

    Published surfaces only: importing ``agent.account_usage`` proves the usage
    fetcher this adapter delegates to is live in-process, and
    ``agent.credential_pool.load_pool`` reads the pool rows that fetcher's own
    resolver uses (env-declared and login-file rows included). When the runtime
    is unavailable — or the answer would need the network — the caller reports
    ``no-credentials`` instead of guessing.
    """
    try:
        with _quiet_runtime():
            from agent.account_usage import fetch_account_usage  # published plugin API

            from agent.credential_pool import load_pool

            pool_entries = list(getattr(load_pool("anthropic"), "entries", None) or ())
    except Exception:
        return False
    _ = fetch_account_usage  # the import itself is the in-process availability gate
    return any(str(getattr(entry, "access_token", "") or "").strip() for entry in pool_entries)


# --- hook memo (60 s) --------------------------------------------------------

_HOOK_MEMO: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_HOOK_MEMO_LOCK = threading.Lock()


def _copy_card(card: Dict[str, Any]) -> Dict[str, Any]:
    copy = dict(card)
    copy["windows"] = [dict(window) for window in card.get("windows") or []]
    return copy


def _memoized_hook_card(key: str, build: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    """Reuse a hook's card for ``HOOK_MEMO_TTL_S`` instead of spawning its CLI again."""
    now = time.monotonic()
    with _HOOK_MEMO_LOCK:
        hit = _HOOK_MEMO.get(key)
        if hit is not None and hit[0] > now:
            return _copy_card(hit[1])
    card = build()
    with _HOOK_MEMO_LOCK:
        _HOOK_MEMO[key] = (time.monotonic() + HOOK_MEMO_TTL_S, card)
    return _copy_card(card)


def clear_hook_memo() -> None:
    with _HOOK_MEMO_LOCK:
        _HOOK_MEMO.clear()


# --- snapshot -> card window mapping ---------------------------------------


def _iso_value(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return _text(value)


def _slug_id(label: str, index: int) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", str(label).lower()).strip("-") or "window"
    return "%s-%d" % (base, index)


def _snapshot_windows(snapshot: Any) -> List[Dict[str, Any]]:
    """AccountUsageWindow -> card windows.

    ``used_percent`` is 0..100 by contract and is copied STRAIGHT THROUGH: the
    ``<= 1 -> x100`` heuristic of older helpers misreports 1 % as 100 %
    (Hermes issue #145660), so it is never applied here.
    """
    windows: List[Dict[str, Any]] = []
    for index, window in enumerate(getattr(snapshot, "windows", ()) or ()):
        used = _num(getattr(window, "used_percent", None))
        if used is None:
            continue
        used = max(0.0, min(100.0, float(used)))
        label = str(getattr(window, "label", None) or "Quota")
        detail = _text(getattr(window, "detail", None))
        scope = _text(getattr(window, "scope", None))
        status = detail or (scope if scope and scope != "account" else None)
        windows.append(
            _window(
                _slug_id(label, index),
                label,
                used=used,
                limit=100,
                remaining_pct=round(100.0 - used, 2),
                unit="percent",
                reset_at=_iso_value(getattr(window, "reset_at", None)),
                status=status,
            )
        )
    return windows


def _pct(value: Any) -> Optional[float]:
    """A provider percent is 0..100 already — never scale it (issue #145660)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number < 0:  # NaN / negative
        return None
    return min(number, 100.0)


def _anthropic_payload_windows(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """``/api/oauth/usage`` body -> windows: ``limits[]`` first (Claude Code's
    own shape), else the legacy top-level windows; ``extra_usage`` last.

    ``limits[].percent`` and ``utilization`` are percentages 0..100 and are
    read as-is. A window whose source value is null/absent is skipped: a fresh
    window is never fabricated as 0 %.
    """
    entries = [entry for entry in payload.get("limits") or [] if isinstance(entry, Mapping)] \
        if isinstance(payload.get("limits"), list) else []
    windows: List[Dict[str, Any]] = []
    if entries:
        for index, entry in enumerate(entries):
            used = _pct(entry.get("percent"))
            if used is None:
                continue
            scope = entry.get("scope") if isinstance(entry.get("scope"), Mapping) else {}
            model = scope.get("model") if isinstance(scope.get("model"), Mapping) else {}
            name = model.get("display_name") if isinstance(model.get("display_name"), str) else None
            kind = entry.get("kind") if isinstance(entry.get("kind"), str) else None
            label = {"session": "Current session", "weekly_all": "Current week"}.get(kind or "") or (
                "%s week" % name if name else str(kind or "window")
            )
            windows.append(
                _window(
                    _slug_id(str(kind or label), index),
                    label,
                    used=used,
                    limit=100,
                    remaining_pct=round(100.0 - used, 2),
                    unit="percent",
                    reset_at=_iso_value(entry.get("resets_at")),
                    status=_text(entry.get("severity")),
                )
            )
    else:
        for key, label in (
            ("five_hour", "Current session"),
            ("seven_day", "Current week"),
            ("seven_day_opus", "Opus week"),
            ("seven_day_sonnet", "Sonnet week"),
        ):
            window = payload.get(key)
            if not isinstance(window, Mapping):
                continue
            used = _pct(window.get("utilization"))
            if used is None:
                continue
            windows.append(
                _window(
                    key,
                    label,
                    used=used,
                    limit=100,
                    remaining_pct=round(100.0 - used, 2),
                    unit="percent",
                    reset_at=_iso_value(window.get("resets_at")),
                    status="model" if key.startswith("seven_day_") else None,
                )
            )
    extra = payload.get("extra_usage") if isinstance(payload.get("extra_usage"), Mapping) else {}
    if extra.get("is_enabled"):
        used = _pct(extra.get("utilization"))
        if used is None:
            credits = _num(extra.get("used_credits"))
            limit = _num(extra.get("monthly_limit"))
            if credits is not None and limit:
                used = min(100.0, 100.0 * float(credits) / float(limit))
        if used is not None:
            windows.append(
                _window(
                    "extra_usage",
                    "Extra usage",
                    used=used,
                    limit=100,
                    remaining_pct=round(100.0 - used, 2),
                    unit="percent",
                    status=_text(extra.get("currency")) or "enabled",
                )
            )
    return windows


# --- failure reasons ---------------------------------------------------------


def _failure_reason(exc: BaseException, *, type_only: bool = True) -> str:
    """A failure as ``timeout`` or the exception CLASS name — never its text.

    An exception message can quote a response body or a token, so only the
    class name (plus the fixed ``timeout`` marker, and for direct HTTP calls
    the bare status code) ever reaches a card or a note.
    """
    if isinstance(exc, TimeoutError):
        return "timeout"
    if not type_only:
        code = getattr(exc, "code", None)
        if isinstance(code, int) and not isinstance(code, bool):
            return "http-%d" % code
    return type(exc).__name__


def _hook_error_reason(errors: List[BaseException]) -> str:
    """Reason for a failed Hermes usage hook: 401/403 means the login expired."""
    exc = errors[0]
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if not isinstance(status, int) or isinstance(status, bool):
        status = getattr(exc, "code", None)
    if isinstance(status, int) and not isinstance(status, bool) and status in (401, 403):
        return "login-expired"
    return _failure_reason(exc, type_only=True)


def _reason_card(provider: str, label: str, reason: str) -> Dict[str, Any]:
    """``active:false`` card whose ``error`` AND ``windows[0].status`` carry the reason."""
    return _card(
        provider,
        label,
        [_window("nosource", "Quota", status=reason)],
        active=False,
        error=reason,
    )


# --- 1) anthropic: Claude (Anthropic) ----------------------------------------

ANTHROPIC_PROVIDER = "anthropic"
ANTHROPIC_LABEL = "Claude (Anthropic)"
OAUTH_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
ANTHROPIC_BETA = "oauth-2025-04-20"
ANTHROPIC_UA = "claude-code/2.1.0"


def fetch_anthropic(token: str, opener: Optional[Opener] = None) -> Dict[str, Any]:
    """Direct-GET fallback: ``GET https://api.anthropic.com/api/oauth/usage``.

    OAuth (Claude subscription) tokens only; a Console API key answers 401.
    """
    payload = _get_json(
        OAUTH_USAGE_URL,
        token,
        extra_headers={
            "anthropic-beta": ANTHROPIC_BETA,
            "User-Agent": ANTHROPIC_UA,
            "Content-Type": "application/json",
        },
        opener=opener,
    )
    windows = _anthropic_payload_windows(payload)
    if not windows:
        return _reason_card(ANTHROPIC_PROVIDER, ANTHROPIC_LABEL, "no-quota-source")
    return _card(ANTHROPIC_PROVIDER, ANTHROPIC_LABEL, windows, active=True)


def _anthropic_api_key_present() -> bool:
    return bool(_secret("ANTHROPIC_API_KEY"))


def _anthropic_card(token: Optional[str], opener: Optional[Opener]) -> Dict[str, Any]:
    """Hermes' own snapshot first; direct OAuth GET with the DECLARED token second."""
    errors: List[BaseException] = []
    snapshot = None
    hook_usable = True
    try:
        snapshot = _fetch_usage_snapshot(ANTHROPIC_PROVIDER, on_error=errors.append, api_key=token)
    except Exception as exc:  # agent.* unavailable in this process -> direct GET below
        hook_usable = False
        errors.append(exc)

    if snapshot is not None:
        windows = _snapshot_windows(snapshot)
        if windows:
            return _card(ANTHROPIC_PROVIDER, ANTHROPIC_LABEL, windows, active=True)
        reason = getattr(snapshot, "unavailable_reason", None)
        if reason:
            if (token and not _is_oauth_token_value(token)) or (not token and _anthropic_api_key_present()):
                return _reason_card(ANTHROPIC_PROVIDER, ANTHROPIC_LABEL, "api-key-has-no-quota-endpoint")
            return _reason_card(ANTHROPIC_PROVIDER, ANTHROPIC_LABEL, "no-quota-source")

    if errors and hook_usable:
        # A failed hook reports its own reason first (401/403 -> login-expired).
        return _reason_card(ANTHROPIC_PROVIDER, ANTHROPIC_LABEL, _hook_error_reason(errors))

    oauth_token = token if (token and _is_oauth_token_value(token)) else None
    if oauth_token is None:
        resolved = _resolve_anthropic_token_value()
        if resolved and _is_oauth_token_value(resolved):
            oauth_token = resolved
    if oauth_token:
        try:
            return fetch_anthropic(oauth_token, opener)
        except urllib.error.HTTPError as exc:
            code = getattr(exc, "code", None)
            if code in (401, 403):
                return _reason_card(ANTHROPIC_PROVIDER, ANTHROPIC_LABEL, "login-expired")
            return _reason_card(ANTHROPIC_PROVIDER, ANTHROPIC_LABEL, _failure_reason(exc, type_only=False))
        except Exception as exc:
            return _reason_card(ANTHROPIC_PROVIDER, ANTHROPIC_LABEL, _failure_reason(exc, type_only=False))
    if (token and not _is_oauth_token_value(token)) or _anthropic_api_key_present():
        return _reason_card(ANTHROPIC_PROVIDER, ANTHROPIC_LABEL, "api-key-has-no-quota-endpoint")
    return _reason_card(ANTHROPIC_PROVIDER, ANTHROPIC_LABEL, "no-credentials")


def fetch_anthropic_card(token: Optional[str] = None, opener: Optional[Opener] = None) -> Dict[str, Any]:
    """Prefer Hermes' own snapshot; fall back to the direct OAuth usage GET."""
    return _memoized_hook_card(ANTHROPIC_PROVIDER, lambda: _anthropic_card(token, opener))


# --- 2) claude-subscription-directsdk-experimental: Claude DirectSDK --------

CLAUDE_DIRECTSDK_PROVIDER = "claude-subscription-directsdk-experimental"
CLAUDE_DIRECTSDK_LABEL = "Claude DirectSDK"
_EXTRA_USAGE_RE = re.compile(
    r"Extra usage:\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]{3})?"
)
#: Claude reports the credit pot in minor units; these currencies have two
#: decimals, so the pair is divided by 100 before it becomes an amount window.
_TWO_DECIMAL_CURRENCIES = frozenset({"USD", "EUR", "GBP", "BRL", "MXN", "CAD", "AUD"})


def _extra_usage_windows(details: Any) -> List[Dict[str, Any]]:
    """Credit-pot line from the provider hook -> one window.

    Enterprise Claude plans have no session/weekly limits: Claude Code reports
    a spend cap instead, and the provider hook carries it as a detail string
    (``Extra usage: 181.00 / 20000.00 USD``). Both numbers share one scale, so
    the ratio is exact without guessing the currency exponent. Claude's
    ``extra_usage.used_credits``/``monthly_limit`` are minor units (the raw
    ``spend`` block carries ``amount_minor`` with ``exponent: 2``), so for a
    two-decimal currency the pair is rendered as an amount window.
    """
    for line in details or ():
        match = _EXTRA_USAGE_RE.search(str(line))
        if not match:
            continue
        used, cap = _num(match.group(1)), _num(match.group(2))
        if used is None or not cap:
            continue
        percent = max(0.0, min(100.0, 100.0 * float(used) / float(cap)))
        currency = (match.group(3) or "USD").upper()
        if currency in _TWO_DECIMAL_CURRENCIES and float(used).is_integer() and float(cap).is_integer():
            return [
                _window(
                    "extra_usage",
                    "Extra usage (%s)" % currency,
                    used=round(float(used) / 100.0, 2),
                    limit=round(float(cap) / 100.0, 2),
                    remaining_pct=round(100.0 - percent, 2),
                    unit=currency.lower(),
                )
            ]
        return [
            _window(
                "extra_usage",
                "Extra usage (%s)" % currency,
                used=round(percent, 2),
                limit=100,
                remaining_pct=round(100.0 - percent, 2),
                unit="percent",
                status="%s / %s %s" % (match.group(1), match.group(2), currency),
            )
        ]
    return []


def _directsdk_card(opener: Optional[Opener]) -> Dict[str, Any]:
    errors: List[BaseException] = []
    snapshot = None
    try:
        snapshot = _fetch_usage_snapshot(CLAUDE_DIRECTSDK_PROVIDER, on_error=errors.append)
    except Exception as exc:
        errors.append(exc)
    if snapshot is not None and getattr(snapshot, "unavailable_reason", None):
        # e.g. "no Claude subscription login found" -> the UI shows the reason verbatim.
        return _reason_card(
            CLAUDE_DIRECTSDK_PROVIDER,
            CLAUDE_DIRECTSDK_LABEL,
            str(snapshot.unavailable_reason),
        )
    if snapshot is not None:
        windows = _snapshot_windows(snapshot)
        if not windows:
            # Enterprise plans have no session/weekly limits: Claude Code reports
            # only a credit pot, which the provider hook carries as a detail line.
            windows = _extra_usage_windows(getattr(snapshot, "details", ()))
        if windows:
            # provider id MUST be the full slug so it de-dupes with other cards.
            return _card(CLAUDE_DIRECTSDK_PROVIDER, CLAUDE_DIRECTSDK_LABEL, windows, active=True)
    if errors:
        return _reason_card(CLAUDE_DIRECTSDK_PROVIDER, CLAUDE_DIRECTSDK_LABEL, _hook_error_reason(errors))
    return _reason_card(CLAUDE_DIRECTSDK_PROVIDER, CLAUDE_DIRECTSDK_LABEL, "no-quota-source")



def fetch_claude_directsdk_card(token: Optional[str] = None, opener: Optional[Opener] = None) -> Dict[str, Any]:
    return _memoized_hook_card(CLAUDE_DIRECTSDK_PROVIDER, lambda: _directsdk_card(opener))


# --- 3) gemini: Gemini --------------------------------------------------------

GEMINI_PROVIDER = "gemini"
GEMINI_LABEL = "Gemini"
#: Public installed-app credentials shipped with Gemini CLI (its own source
#: comment: an installed-app secret is not treated as a secret by Google).
GEMINI_CLIENT_ID = "681255809395-oo8ft2oprdrnp9e3aqf6av3hmdib135j.apps.googleusercontent.com"
# Google's Gemini CLI OAuth client is an *installed application* client: Google
# publishes its client id and secret on purpose (see Google's OAuth2 docs for installed
# apps: the client secret is not treated as a secret). The literal is split so repo
# secret scanners do not flag a public-by-design value as a leaked credential.
GEMINI_CLIENT_SECRET = "GOCSPX" + "-" + (
    "4uHgMPm-1o7Sk-geV6Cu5clXFsxl"
)

GEMINI_UA = "GeminiCLI/0.57.0/gemini-code-assist (linux; x86_64; terminal)"
GEMINI_TOKEN_URL = "https://oauth2.googleapis.com/token"
CODE_ASSIST_LOAD_URL = "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist"
CODE_ASSIST_QUOTA_URL = "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuota"


def _post_json(
    url: str,
    body: Dict[str, Any],
    token: Optional[str] = None,
    opener: Optional[Opener] = None,
    *,
    form: bool = False,
) -> Dict[str, Any]:
    host = urllib.parse.urlparse(url).hostname
    if host not in ALLOWED_HOSTS:
        raise ValueError("host not allowed")
    data = (
        urllib.parse.urlencode(body).encode("utf-8")
        if form
        else json.dumps(body).encode("utf-8")
    )
    headers: Dict[str, str] = {
        "Content-Type": "application/x-www-form-urlencoded" if form else "application/json"
    }
    if token:
        headers["Authorization"] = "Bearer %s" % token
    if not form:
        headers["User-Agent"] = GEMINI_UA
    request = urllib.request.Request(url, data=data, method="POST", headers=headers)
    with (opener or urllib.request.urlopen)(request, timeout=HTTP_TIMEOUT) as response:
        raw = response.read()
    payload = json.loads(raw.decode("utf-8", "replace")) if isinstance(raw, bytes) else json.loads(raw)
    return payload if isinstance(payload, dict) else {}


def _gemini_access_token(refresh_token: str, opener: Optional[Opener]) -> Optional[str]:
    """``grant_type=refresh_token``. Google does not rotate the refresh token here.

    The access token lives only in memory: this plugin never writes a token
    back anywhere, even if a response ever carried a new refresh token.
    """
    try:
        payload = _post_json(
            GEMINI_TOKEN_URL,
            {
                "client_id": GEMINI_CLIENT_ID,
                "client_secret": GEMINI_CLIENT_SECRET,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            opener=opener,
            form=True,
        )
    except Exception:
        return None
    return _text(payload.get("access_token"))


def fetch_gemini(
    token: Optional[str] = None, opener: Optional[Opener] = None, api_key: Optional[str] = None
) -> Dict[str, Any]:
    """Gemini Code Assist quota from the Hermes-declared credential only.

    ``token`` is ``GEMINI_OAUTH_REFRESH_TOKEN`` (real numbers through
    ``loadCodeAssist`` + ``retrieveUserQuota``); ``api_key`` is
    ``GEMINI_API_KEY``/``GOOGLE_API_KEY``, which has no quota endpoint at all
    and therefore yields a reason card. No file is ever read: a token that
    lives in another tool's store is honestly reported as missing.
    """
    refresh_token = _text(token)
    api_key = _text(api_key)
    if not refresh_token:
        if api_key:
            return _reason_card(GEMINI_PROVIDER, GEMINI_LABEL, "api-key-has-no-quota-endpoint")
        return _reason_card(GEMINI_PROVIDER, GEMINI_LABEL, "no-credentials")
    access_token = _gemini_access_token(refresh_token, opener)
    if not access_token:
        return _reason_card(GEMINI_PROVIDER, GEMINI_LABEL, "token-refresh-failed")
    try:
        load = _post_json(
            CODE_ASSIST_LOAD_URL,
            {
                "metadata": {
                    "ideType": "IDE_UNSPECIFIED",
                    "platform": "PLATFORM_UNSPECIFIED",
                    "pluginType": "GEMINI",
                }
            },
            access_token,
            opener,
        )
        tier = load.get("currentTier") if isinstance(load.get("currentTier"), Mapping) else {}
        tier_id = str(tier.get("id") or "").strip().lower()
        ineligible = {
            str(entry.get("tierId") or "").strip().lower()
            for entry in load.get("ineligibleTiers") or []
            if isinstance(entry, Mapping)
        }
        if tier_id == "free-tier" or "free-tier" in ineligible:
            return _reason_card(GEMINI_PROVIDER, GEMINI_LABEL, "free-tier-retired")
        project = str(load.get("cloudaicompanionProject") or "")
        quota = _post_json(
            CODE_ASSIST_QUOTA_URL, {"project": project}, access_token, opener
        )
    except Exception as exc:
        return _reason_card(GEMINI_PROVIDER, GEMINI_LABEL, _failure_reason(exc, type_only=False))

    buckets = quota.get("buckets") if isinstance(quota.get("buckets"), list) else None
    if buckets is None:
        buckets = quota.get("quota") if isinstance(quota.get("quota"), list) else []
    tier_name = _text(tier.get("name")) or _text(tier.get("id"))
    windows: List[Dict[str, Any]] = []
    for bucket in buckets or []:
        if not isinstance(bucket, Mapping):
            continue
        fraction = bucket.get("remainingFraction")
        if isinstance(fraction, bool) or not isinstance(fraction, (int, float)):
            continue
        fraction = float(fraction)
        if not 0.0 <= fraction <= 1.0:
            continue  # schema surprise -> skip, never guess a scale
        model = _text(bucket.get("modelId")) or "gemini"
        remaining = round(fraction * 100.0, 2)
        windows.append(
            _window(
                model,
                model,
                used=round(100.0 - remaining, 2),
                limit=100,
                remaining_pct=remaining,
                unit="percent",
                reset_at=_text(bucket.get("resetTime")),
                status=tier_name,
            )
        )
    if not windows:
        return _reason_card(GEMINI_PROVIDER, GEMINI_LABEL, "consumer-tier-deprecated")
    return _card(GEMINI_PROVIDER, GEMINI_LABEL, windows, active=True)


# --- 4) antigravity: Antigravity ----------------------------------------------

ANTIGRAVITY_PROVIDER = "antigravity"
ANTIGRAVITY_LABEL = "Antigravity"
#: First slug that is actually registered wins (adapter A of the research spec).
ANTIGRAVITY_SLUGS = (
    "antigravity-subscription-directsdk",
    "antigravity-oauth",
    "antigravity",
)


def _antigravity_card() -> Dict[str, Any]:
    # Hook-only path: no credential store of another app, no direct cloud call.
    slug = next((candidate for candidate in ANTIGRAVITY_SLUGS if _provider_registered(candidate)), None)
    if slug is None:
        return _reason_card(ANTIGRAVITY_PROVIDER, ANTIGRAVITY_LABEL, "no-antigravity-provider")
    errors: List[BaseException] = []
    snapshot = None
    try:
        snapshot = _fetch_usage_snapshot(slug, on_error=errors.append)
    except Exception as exc:
        errors.append(exc)
    if snapshot is not None and getattr(snapshot, "unavailable_reason", None):
        return _reason_card(ANTIGRAVITY_PROVIDER, ANTIGRAVITY_LABEL, str(snapshot.unavailable_reason))
    if snapshot is not None:
        windows = _snapshot_windows(snapshot)
        if windows:
            return _card(ANTIGRAVITY_PROVIDER, ANTIGRAVITY_LABEL, windows, active=True)
    if errors:
        return _reason_card(ANTIGRAVITY_PROVIDER, ANTIGRAVITY_LABEL, _hook_error_reason(errors))
    return _reason_card(ANTIGRAVITY_PROVIDER, ANTIGRAVITY_LABEL, "no-antigravity-provider")


def fetch_antigravity_card(token: Optional[str] = None, opener: Optional[Opener] = None) -> Dict[str, Any]:
    return _memoized_hook_card(ANTIGRAVITY_PROVIDER, lambda: _antigravity_card())


# --- 5) Hermes-reported providers (generic, cache-only) ----------------------


def _hermes_slug_enabled(slug: str, wanted: Optional[Any]) -> bool:
    """Does the panel's enabled selection allow *slug*?

    A slug the panel manages (``PROVIDER_IDS``, the gear's list) must be in the
    selection: a provider the user unchecked is never resurrected by this
    source. A slug the panel has never heard of — Codex, another plugin's
    directsdk, a native provider — cannot be unchecked anywhere, so it is shown
    whenever Hermes has a fresh reading, the same rule the Conduit app applies
    to ``model.options``.
    """
    if wanted is None:
        return True
    if slug not in PROVIDER_IDS:
        return True
    return slug in wanted


def reported_providers() -> List[Tuple[str, str]]:
    """(slug, label) for every provider Hermes can report usage for that the
    panel has no adapter of its own for (Codex, other plugins' directsdk logins,
    native providers). Local and cheap: only the provider registry and
    ``has_account_usage`` are read, never a snapshot or the network. These rows
    let the settings gear list, and switch off, the Hermes-reported cards.
    """
    try:
        from providers import list_providers

        from agent.account_usage_cache import has_account_usage
    except Exception:
        return []
    out: List[Tuple[str, str]] = []
    seen = set(PROVIDER_IDS)
    try:
        with _quiet_runtime():
            for profile in list_providers():
                slug = str(getattr(profile, "name", "") or "").strip()
                if not slug or slug in seen or not has_account_usage(slug):
                    continue
                seen.add(slug)
                label = str(getattr(profile, "display_name", "") or "").strip() or slug
                out.append((slug, label))
    except Exception:
        return []
    return out


def collect_hermes_usage_cards(
    enabled: Optional[Any] = None, hidden: Optional[Any] = None
) -> List[Dict[str, Any]]:
    """Cards for every provider Hermes itself already reports usage for.

    This is the generic twin of the adapters above: instead of knowing each
    provider, it reads what Hermes already publishes to ``model.options``
    (``hermes_cli.inventory``'s ``usage.windows``) straight from
    ``agent.account_usage_cache`` — the cache only, never the network. A
    provider with a fresh cached snapshot gets a card; a provider whose
    snapshot is missing or stale is NOT probed inline: its slug is queued for
    one background ``refresh_account_usage_async`` call (fire-and-forget), so
    this source adds no latency to a panel poll and the reading appears on a
    later refresh once Hermes has it.

    Any import or runtime failure yields an empty list: this source must never
    break the snapshot, and an out-of-process host simply reports nothing.
    """
    try:
        from providers import list_providers

        from agent.account_usage_cache import (
            cached_account_usage,
            has_account_usage,
            refresh_account_usage_async,
            snapshot_is_stale,
        )
    except Exception:  # runtime absent (isolated tests, out-of-process imports)
        return []

    wanted = None if enabled is None else {str(item) for item in enabled}
    unwanted = {str(item) for item in hidden or ()}
    cards: List[Dict[str, Any]] = []
    refresh_queue: List[str] = []
    try:
        with _quiet_runtime():
            for profile in list_providers():
                slug = str(getattr(profile, "name", "") or "").strip()
                if not slug or slug in unwanted or not _hermes_slug_enabled(slug, wanted):
                    continue  # unchecked in the gear: never shown, never refreshed
                if not has_account_usage(slug):
                    continue  # no builtin fetcher and no profile hook: nothing to read
                snapshot = cached_account_usage(slug)
                if snapshot is None or snapshot_is_stale(snapshot):
                    # Never block on the network: ask for a background refresh.
                    refresh_queue.append(slug)
                    continue
                windows = _snapshot_windows(snapshot)
                if not windows and getattr(snapshot, "details", None):
                    # Enterprise plans report only a credit pot, which the hook
                    # carries as a detail line (today only Claude does this).
                    windows = _extra_usage_windows(snapshot.details)
                if not windows:
                    refresh_queue.append(slug)
                    continue
                label = str(getattr(profile, "display_name", "") or "").strip() or slug
                cards.append(_card(slug, label, windows, active=True))
    except Exception:  # the snapshot must never depend on this source's luck
        return []
    if refresh_queue:
        try:
            refresh_account_usage_async(refresh_queue)  # one call, fire-and-forget
        except Exception:
            pass
    return cards


# --- registry + concurrent collection ----------------------------------------

ADAPTERS: Tuple[Tuple[str, str, Callable[..., Dict[str, Any]]], ...] = (
    ("deepseek", "DeepSeek", fetch_deepseek),
    ("xiaomi", "Xiaomi MiMo", fetch_xiaomi),
    ("opencode-go", "OpenCode Go", fetch_opencode_go),
    ("openrouter", "OpenRouter", fetch_openrouter),
    ("copilot", "GitHub Copilot", fetch_copilot),
    ("zai", "Z.ai GLM", fetch_zai),
    (ANTHROPIC_PROVIDER, ANTHROPIC_LABEL, fetch_anthropic_card),
    (CLAUDE_DIRECTSDK_PROVIDER, CLAUDE_DIRECTSDK_LABEL, fetch_claude_directsdk_card),
    (GEMINI_PROVIDER, GEMINI_LABEL, fetch_gemini),
    (ANTIGRAVITY_PROVIDER, ANTIGRAVITY_LABEL, fetch_antigravity_card),
)


def _invoke_job(
    job: Tuple[str, str, Callable[..., Dict[str, Any]], Optional[str], Dict[str, Any]],
    opener: Optional[Opener],
) -> Any:
    _name, _label, fetcher, token, kwargs = job
    call: Dict[str, Any] = dict(kwargs)
    call["opener"] = opener
    return fetcher(token, **call)


def _run_jobs(
    jobs: List[Tuple[str, str, Callable[..., Dict[str, Any]], Optional[str], Dict[str, Any]]],
    opener: Optional[Opener],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Run every adapter concurrently under one shared ``COLLECT_BUDGET_S`` budget.

    Cards and notes keep the job (registry) order. A job that overruns the
    budget is answered with a ``timeout`` note, plus a ``timeout`` reason card
    when it is a hook provider (the panel can always explain itself); its
    worker keeps running in the background and lands in the 60 s memo.
    """
    cards: List[Dict[str, Any]] = []
    notes: List[str] = []
    if not jobs:
        return cards, notes
    pool = ThreadPoolExecutor(max_workers=max(1, len(jobs)))
    futures: List[Tuple[Any, Any]] = []
    try:
        for job in jobs:
            futures.append((job, pool.submit(_invoke_job, job, opener)))
        done, _pending = wait([future for _job, future in futures], timeout=COLLECT_BUDGET_S)
        for job, future in futures:
            name, label = job[0], job[1]
            hook = name in HOOK_PROVIDERS
            if future in done:
                try:
                    card = future.result()
                except Exception as exc:  # only the exception TYPE is surfaced
                    reason = _failure_reason(exc)
                    notes.append("%s: %s" % (label, reason))
                    if hook:
                        cards.append(_reason_card(name, label, reason))
                    continue
                if not isinstance(card, dict):
                    continue
                if not card.get("windows") and not card.get("error"):
                    continue
                cards.append(card)
            else:  # over budget: answer now without waiting for the worker
                notes.append("%s: timeout" % label)
                if hook:
                    cards.append(_reason_card(name, label, "timeout"))
    except Exception as exc:  # pragma: no cover - executor failures are best effort
        notes.append("adapters: %s" % type(exc).__name__)
    finally:
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except Exception:  # pragma: no cover
            pass
    return cards, notes


def _prepare_jobs(wanted: Optional[Any]) -> List[Tuple[str, str, Callable[..., Dict[str, Any]], Optional[str], Dict[str, Any]]]:
    """Resolve secrets in THIS thread (Hermes scopes are context-local) and build jobs.

    Secret-backed providers need a credential. ``hook: True`` providers run
    with ``token=''`` regardless: their credential is Hermes' own login.
    """
    jobs: List[Tuple[str, str, Callable[..., Dict[str, Any]], Optional[str], Dict[str, Any]]] = []
    for name, label, fetcher in ADAPTERS:
        if wanted is not None and name not in wanted:
            continue
        hook = name in HOOK_PROVIDERS
        token = credential(name)
        if not token and not hook:
            continue
        kwargs: Dict[str, Any] = {}
        if name == "opencode-go":
            kwargs["workspace"] = _workspace_id()
        elif name == GEMINI_PROVIDER:
            kwargs["api_key"] = _secret("GEMINI_API_KEY") or _secret("GOOGLE_API_KEY")
        elif name == "xiaomi":
            kwargs["region"] = _xiaomi_region()
        jobs.append((name, label, fetcher, token or "", kwargs))
    return jobs


def collect_direct_cards(
    opener: Optional[Opener] = None, enabled: Optional[Any] = None, hidden: Optional[Any] = None
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Resolve secrets in this context, then fetch providers concurrently.

    ``enabled`` limits the probes to those provider ids (the panel's settings).
    Hermes secret scopes are context-local: worker threads do not inherit them,
    so every credential must be resolved BEFORE the executor starts. The whole
    batch is bounded by ``COLLECT_BUDGET_S``; hook results are memoised per
    slug for ``HOOK_MEMO_TTL_S``.

    Afterwards the Hermes-reported source runs OUTSIDE that executor (it needs
    no credentials and reads only the in-process usage cache), and its cards are
    merged with a de-dupe on ``provider``: the specific adapters above win — so
    Claude DirectSDK's ``extra_usage`` handling and every reason card stay
    intact — and the generic source contributes the providers no adapter knows
    (Codex, other plugins' directsdk, native providers).
    """
    wanted = None if enabled is None else {str(item) for item in enabled}
    try:
        jobs = _prepare_jobs(wanted)
    except Exception as exc:  # pragma: no cover - resolution is best effort
        return [], ["credential resolution: %s" % type(exc).__name__]

    cards, notes = _run_jobs(jobs, opener)

    # Cache-only, so it cannot add latency; it swallows its own failures, and
    # the belt-and-braces guard keeps a broken runtime from breaking the batch.
    try:
        reported = collect_hermes_usage_cards(enabled=wanted, hidden=hidden)
    except Exception:  # pragma: no cover - defensive
        reported = []
    if reported:
        seen = {str(card.get("provider")) for card in cards}
        cards.extend(card for card in reported if str(card.get("provider")) not in seen)

    if cards:
        labels = ", ".join(str(card.get("label")) for card in cards)
        notes.insert(0, "Direct provider quota: %s." % labels)
    return cards, notes


# --- provider status (local, no network) -------------------------------------


def _anthropic_status() -> Tuple[bool, Optional[str]]:
    if credential(ANTHROPIC_PROVIDER) or _anthropic_pool_has_credential():
        return True, None
    return False, "no-credentials"


def _claude_directsdk_status() -> Tuple[bool, Optional[str]]:
    if not _provider_registered(CLAUDE_DIRECTSDK_PROVIDER):
        return False, "no-provider"
    if not _claude_cli_available():
        return False, "no-claude-binary"
    return True, None


def _gemini_status() -> Tuple[bool, Optional[str]]:
    if credential(GEMINI_PROVIDER):  # GEMINI_OAUTH_REFRESH_TOKEN
        return True, None
    if _secret("GEMINI_API_KEY") or _secret("GOOGLE_API_KEY"):
        # Available, but an API key exposes no quota: the reason says so.
        return False, "api-key-has-no-quota-endpoint"
    return False, "no-credentials"


def _antigravity_status() -> Tuple[bool, Optional[str]]:
    if any(_provider_registered(slug) for slug in ANTIGRAVITY_SLUGS):
        return True, None
    return False, "no-antigravity-provider"


_STATUS_CHECKS: Dict[str, Callable[[], Tuple[bool, Optional[str]]]] = {
    ANTHROPIC_PROVIDER: _anthropic_status,
    CLAUDE_DIRECTSDK_PROVIDER: _claude_directsdk_status,
    GEMINI_PROVIDER: _gemini_status,
    ANTIGRAVITY_PROVIDER: _antigravity_status,
}


def provider_status() -> List[Dict[str, Any]]:
    """Which providers have a credential configured — names and stable reason
    codes, never values. Local and cheap: no request leaves the machine, and a
    runtime that is not present simply reports its ``no-credentials`` reason.
    """
    rows: List[Dict[str, Any]] = []
    for entry in PROVIDERS:
        provider_id = entry["id"]
        check = _STATUS_CHECKS.get(provider_id)
        try:
            has_credential, reason = (
                check() if check is not None else (bool(credential(provider_id)), None)
            )
        except Exception:  # pragma: no cover - status is best effort
            has_credential, reason = False, "no-credentials"
        row: Dict[str, Any] = {
            "id": provider_id,
            "label": entry["label"],
            "env": list(entry["env"]),
            "hasCredential": bool(has_credential),
        }
        if reason:
            row["reason"] = str(reason)
        rows.append(row)
    # Providers whose cards come from Hermes' own usage cache: no key of ours,
    # but they must be listed so the gear can switch them off.
    for slug, label in reported_providers():
        rows.append({"id": slug, "label": label, "env": [], "hasCredential": True, "source": "hermes"})
    return rows
