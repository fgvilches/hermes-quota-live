"""Direct provider quota adapters for the Hermes quota panel.

Credentials are resolved exclusively through Hermes' secret resolver for the
variables declared in plugin.yaml (optional_env). No credential-store files,
.env files, or another tool's login are ever read. Each provider's official
HTTPS API is called and the answer is mapped to the panel's card contract.
No secret is logged, persisted, or sent to a third party.

A provider is only probed when it has a credential AND the user has not
disabled it in the panel's settings (see ``enabled`` in ``collect_direct_cards``).
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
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
    "token-plan-cn.xiaomimimo.com",
    "token-plan-sgp.xiaomimimo.com",
}
HTTP_TIMEOUT = 6.0
USER_AGENT = "hermes-quota/1.0"

Opener = Callable[..., Any]

#: Single source of truth for the providers the panel knows about. ``env`` lists
#: the credential names, in priority order; the first non-empty one wins. Only
#: the NAMES travel to the renderer (never a value), so the settings dialog can
#: tell the user which variable to set.
PROVIDERS: Tuple[Dict[str, Any], ...] = (
    {"id": "deepseek", "label": "DeepSeek", "env": ("DEEPSEEK_API_KEY",)},
    {"id": "xiaomi", "label": "Xiaomi MiMo", "env": ("XIAOMI_API_KEY",)},
    {"id": "opencode-go", "label": "OpenCode Go", "env": ("OPENCODE_GO_API_KEY",)},
    {"id": "openrouter", "label": "OpenRouter", "env": ("OPENROUTER_API_KEY",)},
    {"id": "copilot", "label": "GitHub Copilot", "env": ("GH_TOKEN", "GITHUB_TOKEN")},
    {"id": "zai", "label": "Z.ai GLM", "env": ("GLM_API_KEY",)},
)
PROVIDER_IDS: Tuple[str, ...] = tuple(entry["id"] for entry in PROVIDERS)
PROVIDER_LABELS: Dict[str, str] = {entry["id"]: entry["label"] for entry in PROVIDERS}
CREDENTIAL_ENV: Dict[str, Tuple[str, ...]] = {entry["id"]: entry["env"] for entry in PROVIDERS}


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


def provider_status() -> List[Dict[str, Any]]:
    """Which providers have a credential configured (names only, never values)."""
    return [
        {
            "id": entry["id"],
            "label": entry["label"],
            "env": list(entry["env"]),
            "hasCredential": bool(credential(entry["id"])),
        }
        for entry in PROVIDERS
    ]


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


ADAPTERS: Tuple[Tuple[str, str, Callable[..., Dict[str, Any]]], ...] = (
    ("deepseek", "DeepSeek", fetch_deepseek),
    ("xiaomi", "Xiaomi MiMo", fetch_xiaomi),
    ("opencode-go", "OpenCode Go", fetch_opencode_go),
    ("openrouter", "OpenRouter", fetch_openrouter),
    ("copilot", "GitHub Copilot", fetch_copilot),
    ("zai", "Z.ai GLM", fetch_zai),
)


def _run_adapter(
    name: str,
    label: str,
    fetcher: Callable[..., Dict[str, Any]],
    token: str,
    workspace: Optional[str],
    region: Optional[str],
    opener: Optional[Opener],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    try:
        kwargs: Dict[str, Any] = {"opener": opener}
        if name == "opencode-go":
            kwargs["workspace"] = workspace
        if name == "xiaomi":
            kwargs["region"] = region
        card = fetcher(token, **kwargs)
        if not card.get("windows") and not card.get("error"):
            return None, None
        return card, None
    except Exception as exc:  # only the exception TYPE is surfaced: never its text
        return None, "%s: %s" % (label, type(exc).__name__)


def collect_direct_cards(
    opener: Optional[Opener] = None, enabled: Optional[Any] = None
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Resolve secrets in this context, then fetch providers concurrently.

    ``enabled`` limits the probes to those provider ids (the panel's settings).
    Hermes secret scopes are context-local: worker threads do not inherit them,
    so every credential must be resolved BEFORE the executor starts.
    """
    wanted = None if enabled is None else {str(item) for item in enabled}
    prepared = []
    try:
        for name, label, fetcher in ADAPTERS:
            if wanted is not None and name not in wanted:
                continue
            token = credential(name)
            if not token:
                continue
            workspace = _workspace_id() if name == "opencode-go" else None
            region = _xiaomi_region() if name == "xiaomi" else None
            prepared.append((name, label, fetcher, token, workspace, region))
    except Exception as exc:  # pragma: no cover - resolution is best effort
        return [], ["credential resolution: %s" % type(exc).__name__]

    try:
        with ThreadPoolExecutor(max_workers=max(1, len(prepared))) as pool:
            results = list(
                pool.map(lambda item: _run_adapter(*item, opener=opener), prepared)
            )
    except Exception as exc:  # pragma: no cover - executor is best effort
        return [], ["adapters: %s" % type(exc).__name__]
    cards = [card for card, _ in results if card is not None]
    notes = [note for _, note in results if note]
    if cards:
        labels = ", ".join(str(card.get("label")) for card in cards)
        notes.insert(0, "Direct provider quota: %s." % labels)
    return cards, notes
