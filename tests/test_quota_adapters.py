"""Tests for direct provider quota adapters (all HTTP is faked; no secrets)."""

from __future__ import annotations

import contextlib
import email.message
import importlib.util
import io
import json
import sys
import threading
import time
import types
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parents[1]
ADAPTER_FILE = PLUGIN_DIR / "dashboard" / "quota_adapters.py"
SPEC = importlib.util.spec_from_file_location("hermes_quota_adapters", str(ADAPTER_FILE))
qa = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = qa
SPEC.loader.exec_module(qa)

SECRET = "SUPERSECRET_VALUE_SHOULD_NEVER_APPEAR"


class FakeResponse:
    def __init__(self, payload):
        self.body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def opener_for(responses):
    def opener(request, timeout=None):
        url = request.full_url
        for fragment, payload in responses.items():
            if fragment in url:
                return FakeResponse(payload)
        raise AssertionError("unexpected URL: " + url)

    return opener


class DirectAdapterTests(unittest.TestCase):
    def test_opencode_go_maps_usd_windows(self):
        responses = {
            "zen/go/v1/usage": {
                "usage": {
                    "rolling": {"status": "ok", "percent": 0, "resetsAt": "2026-11-23T00:08:24Z"},
                    "weekly": {"status": "rate-limited", "percent": 100, "resetsAt": "2026-11-23T00:00:00Z"},
                    "monthly": {"status": "ok", "percent": 81, "resetsAt": "2026-12-02T19:55:59Z"},
                }
            },
            "console/api/go/status": {
                "access": {
                    "meters": {
                        "fiveHour": {"usedMicroCents": "0", "limitMicroCents": "1200000000"},
                        "week": {"usedMicroCents": "3000000000", "limitMicroCents": "3000000000"},
                        "month": {"usedMicroCents": "4889000000", "limitMicroCents": "6000000000"},
                    }
                }
            },
        }
        with patch.object(qa, "_workspace_id", lambda: "wrk_test"):
            card = qa.fetch_opencode_go(SECRET, opener=opener_for(responses))
        self.assertEqual(card["provider"], "opencode-go")
        self.assertEqual(len(card["windows"]), 3)
        rolling, weekly, monthly = card["windows"]
        self.assertEqual((rolling["used"], rolling["limit"]), (0.0, 12.0))
        self.assertEqual(rolling["remainingPct"], 100.0)
        self.assertEqual(weekly["remainingPct"], 0.0)
        self.assertEqual(weekly["status"], "rate-limited")
        self.assertEqual(monthly["remainingPct"], 18.5)
        self.assertTrue(all(w["unit"] == "usd" for w in card["windows"]))
        self.assertNotIn(SECRET, json.dumps(card))

    def test_opencode_go_falls_back_to_percent_without_workspace(self):
        responses = {
            "zen/go/v1/usage": {
                "usage": {"rolling": {"percent": 40, "status": "ok"}}
            }
        }
        with patch.object(qa, "_workspace_id", lambda: None):
            card = qa.fetch_opencode_go(SECRET, opener=opener_for(responses))
        window = card["windows"][0]
        self.assertEqual((window["used"], window["limit"], window["remainingPct"]), (40, 100, 60))
        self.assertEqual(window["unit"], "percent")

    def test_openrouter_uses_budget_and_free_requests(self):
        responses = {
            "api/v1/key": {
                "data": {
                    "budgets": [
                        {
                            "id": "b1",
                            "name": "Mensual",
                            "limit_usd": 10,
                            "spend_usd": 2.5,
                            "remaining_usd": 7.5,
                            "resets_at": "2026-12-01T00:00:00Z",
                            "scope": "monthly",
                        }
                    ],
                    "free_model_daily_requests": {"used": 7, "limit": 50},
                }
            }
        }
        card = qa.fetch_openrouter(SECRET, opener=opener_for(responses))
        self.assertEqual(len(card["windows"]), 2)
        budget, free = card["windows"]
        self.assertEqual((budget["used"], budget["limit"], budget["remainingPct"]), (2.5, 10, 75.0))
        self.assertEqual((free["used"], free["limit"], free["unit"]), (7, 50, "requests"))
        self.assertNotIn(SECRET, json.dumps(card))

    def test_openrouter_does_not_invent_a_credit_limit(self):
        responses = {
            "api/v1/key": {
                "data": {"limit": None, "budgets": [], "free_model_daily_requests": {"used": 0, "limit": 50}}
            }
        }
        card = qa.fetch_openrouter(SECRET, opener=opener_for(responses))
        self.assertEqual([w["id"] for w in card["windows"]], ["free_daily_requests"])

    def test_copilot_maps_only_categories_with_quota(self):
        responses = {
            "copilot_internal/user": {
                "copilot_plan": "individual",
                "quota_reset_date_utc": "2026-12-01T00:00:00Z",
                "quota_snapshots": {
                    "chat": {
                        "has_quota": True,
                        "entitlement": 200,
                        "remaining": 150,
                        "percent_remaining": 75,
                        "token_based_billing": True,
                    },
                    "premium_interactions": {"has_quota": False, "entitlement": 0},
                },
            }
        }
        card = qa.fetch_copilot(SECRET, opener=opener_for(responses))
        self.assertEqual(len(card["windows"]), 1)
        window = card["windows"][0]
        self.assertEqual((window["used"], window["limit"], window["unit"]), (50, 200, "credits"))
        self.assertEqual(window["status"], "individual")

    def test_zai_without_plan_is_reported_not_fabricated(self):
        card = qa.fetch_zai(SECRET, opener=opener_for({"quota/limit": {"success": False, "code": 500}}))
        self.assertEqual(card["windows"], [])
        self.assertIn("no coding plan", card["error"])
        self.assertFalse(card["active"])

    def test_deepseek_reports_balance_without_inventing_a_percentage(self):
        card = qa.fetch_deepseek(
            SECRET,
            opener=opener_for(
                {
                    "user/balance": {
                        "is_available": True,
                        "balance_infos": [
                            {
                                "currency": "USD",
                                "total_balance": "9.35",
                                "granted_balance": "0.00",
                                "topped_up_balance": "9.35",
                            }
                        ],
                    }
                }
            ),
        )
        self.assertEqual(card["provider"], "deepseek")
        self.assertTrue(card["active"])
        window = card["windows"][0]
        self.assertEqual(window["remaining"], 9.35)
        self.assertEqual(window["unit"], "USD")
        self.assertNotIn("limit", window)
        self.assertNotIn("used", window)
        self.assertNotIn("remainingPct", window)
        self.assertIn("topped up 9.35 USD", window["note"])
        self.assertNotIn(SECRET, json.dumps(card))

    def test_deepseek_keeps_currencies_separate(self):
        card = qa.fetch_deepseek(
            SECRET,
            opener=opener_for(
                {
                    "user/balance": {
                        "is_available": True,
                        "balance_infos": [
                            {"currency": "USD", "total_balance": "1.50"},
                            {"currency": "CNY", "total_balance": "20.00"},
                        ],
                    }
                }
            ),
        )
        self.assertEqual([w["id"] for w in card["windows"]], ["balance_usd", "balance_cny"])
        self.assertEqual([w["remaining"] for w in card["windows"]], [1.5, 20])

    def test_deepseek_unavailable_account_is_not_active(self):
        card = qa.fetch_deepseek(
            SECRET,
            opener=opener_for(
                {"user/balance": {"is_available": False, "balance_infos": [{"currency": "USD", "total_balance": "0"}]}}
            ),
        )
        self.assertFalse(card["active"])
        self.assertEqual(card["windows"][0]["status"], "API calls unavailable")

    def test_copilot_without_subscription_is_reported_not_fabricated(self):
        card = qa.fetch_copilot(
            SECRET,
            opener=opener_for({"copilot_internal/user": {"access_type_sku": "none", "quota_snapshots": {}}}),
        )
        self.assertEqual(card["windows"], [])
        self.assertFalse(card["active"])
        self.assertIn("no Copilot quota", card["error"])

    def test_provider_status_reports_names_never_values(self):
        with patch.object(qa, "_secret", side_effect=lambda n: SECRET if n == "DEEPSEEK_API_KEY" else None), \
             patch.object(qa, "_anthropic_pool_has_credential", return_value=False), \
             patch.object(qa, "_provider_registered", return_value=False), \
             patch.object(qa, "_claude_cli_available", return_value=False), \
             patch.object(qa, "reported_providers", return_value=[]):
            rows = qa.provider_status()
        self.assertEqual([row["id"] for row in rows], list(qa.PROVIDER_IDS))
        deepseek = next(row for row in rows if row["id"] == "deepseek")
        self.assertTrue(deepseek["hasCredential"])
        self.assertEqual(deepseek["env"], ["DEEPSEEK_API_KEY"])
        self.assertFalse(next(row for row in rows if row["id"] == "zai")["hasCredential"])
        self.assertNotIn(SECRET, json.dumps(rows))

    def test_collect_respects_the_enabled_selection(self):
        opener = opener_for({"user/balance": {"is_available": True, "balance_infos": [{"currency": "USD", "total_balance": "3"}]}})
        # hermes_runtime([]): the generic source sees no providers -> no network.
        with hermes_runtime([]), patch.object(qa, "credential", lambda provider: SECRET), patch.object(
            qa, "_workspace_id", lambda: None
        ):
            cards, notes = qa.collect_direct_cards(opener=opener, enabled=["deepseek"])
        self.assertEqual([card["provider"] for card in cards], ["deepseek"])
        self.assertTrue(any("Direct provider quota: DeepSeek" in note for note in notes))

    def test_collect_direct_cards_is_sanitized(self):
        """Direct adapters plus hook providers, one pass, one order, no leaks."""
        responses = {
            "user/balance": {
                "is_available": True,
                "balance_infos": [{"currency": "USD", "total_balance": "1.00"}],
            },
            "zen/go/v1/usage": {"usage": {"rolling": {"percent": 5}}},
            "api/v1/key": {"data": {"free_model_daily_requests": {"used": 1, "limit": 50}}},
            "platform/token_plan": {
                "plan_code": "standard",
                "period": {"start_at": "2026-11-30 19:20:19", "end_at": "2026-12-30 23:59:59"},
                "quota": {"total_credits": 1000, "used_credits": 250, "remaining_credits": 750},
                "auto_renew": True,
            },
            "copilot_internal/user": {
                "quota_snapshots": {
                    "chat": {
                        "has_quota": True,
                        "entitlement": 10,
                        "remaining": 8,
                        "percent_remaining": 80,
                    }
                }
            },
            "quota/limit": {"success": False, "code": 500},
            # anthropic fallback GET (the hook is stubbed to no snapshot)
            "api/oauth/usage": {"limits": [{"kind": "weekly_all", "percent": 40, "severity": "normal"}]},
            # gemini: refresh refused -> token-refresh-failed reason card
            "googleapis.com/token": urllib.error.URLError("refused"),
        }
        opener = RecordingOpener(responses)
        # hermes_runtime([]): the generic source sees no providers -> no network.
        with hermes_runtime([]), \
             patch.object(qa, "credential", lambda provider: SECRET), \
             patch.object(qa, "_workspace_id", lambda: None), \
             patch.object(qa, "_xiaomi_region", lambda: None), \
             patch.object(qa, "_fetch_usage_snapshot", return_value=None), \
             patch.object(qa, "_provider_registered", return_value=False):
            cards, notes = qa.collect_direct_cards(opener=opener)
        self.assertEqual([card["provider"] for card in cards], list(qa.PROVIDER_IDS))
        by_id = {card["provider"]: card for card in cards}
        self.assertFalse(by_id["zai"]["active"])
        self.assertEqual(by_id["anthropic"]["windows"][0]["used"], 40)
        self.assertEqual(by_id["claude-subscription-directsdk-experimental"]["error"], "no-quota-source")
        self.assertEqual(by_id["gemini"]["error"], "token-refresh-failed")
        self.assertEqual(by_id["antigravity"]["error"], "no-antigravity-provider")
        self.assertTrue(
            all(card["active"] is False for provider, card in by_id.items()
                if provider in ("zai", "claude-subscription-directsdk-experimental", "gemini", "antigravity"))
        )
        rendered = json.dumps({"cards": cards, "notes": notes})
        self.assertNotIn(SECRET, rendered)
        self.assertTrue(any("Direct provider quota" in note for note in notes))


    # --- Xiaomi MiMo Token Plan -------------------------------------------

    XIAOMI_PAYLOAD = {
        "object": "token_plan",
        "plan_code": "standard",
        "period": {"start_at": "2026-11-30 19:20:19", "end_at": "2026-12-30 23:59:59"},
        "quota": {
            "total_credits": 11_000_000_000,
            "used_credits": 158_809_836,
            "remaining_credits": 10_841_190_164,
        },
        "auto_renew": True,
    }

    def test_xiaomi_maps_token_plan_credits(self):
        card = qa.fetch_xiaomi(
            SECRET,
            opener=opener_for({"platform/token_plan": self.XIAOMI_PAYLOAD}),
            region="sgp",
        )
        self.assertEqual(card["provider"], "xiaomi")
        self.assertEqual(card["plan"], "standard")
        window = card["windows"][0]
        self.assertEqual(window["unit"], "credits")
        self.assertEqual(window["used"], 158_809_836)
        self.assertEqual(window["limit"], 11_000_000_000)
        self.assertAlmostEqual(window["remainingPct"], 98.56, delta=0.01)
        self.assertEqual(window["resetAt"], "2026-12-30T23:59:59Z")
        self.assertEqual(window["note"], "auto-renew on")

    def test_xiaomi_prefers_the_configured_region(self):
        seen = []

        def opener(request, timeout=None):
            seen.append(request.full_url)
            return FakeResponse(self.XIAOMI_PAYLOAD)

        qa.fetch_xiaomi(SECRET, opener=opener, region="sgp")
        self.assertEqual(seen, ["https://token-plan-sgp.xiaomimimo.com/v1/platform/token_plan"])

    def test_xiaomi_falls_back_to_the_other_region(self):
        seen = []

        def opener(request, timeout=None):
            seen.append(request.full_url)
            if "token-plan-cn" in request.full_url:
                raise OSError("unreachable")
            return FakeResponse(self.XIAOMI_PAYLOAD)

        card = qa.fetch_xiaomi(SECRET, opener=opener, region="cn")
        self.assertTrue(card["active"])
        self.assertEqual(
            [url.split("/")[2] for url in seen],
            ["token-plan-cn.xiaomimimo.com", "token-plan-sgp.xiaomimimo.com"],
        )

    def test_xiaomi_region_is_inferred_from_the_base_url(self):
        with patch.object(
            qa,
            "_secret",
            side_effect=lambda n: "https://token-plan-sgp.xiaomimimo.com/v1"
            if n == "XIAOMI_BASE_URL"
            else None,
        ):
            self.assertEqual(qa._xiaomi_region(), "sgp")

    def test_xiaomi_without_plan_is_inactive(self):
        card = qa.fetch_xiaomi(
            SECRET, opener=opener_for({"platform/token_plan": {"quota": {}}}), region="cn"
        )
        self.assertEqual(card["windows"], [])
        self.assertFalse(card["active"])
        self.assertIn("no Token Plan credits", card["error"])

    def test_xiaomi_credential_is_declared(self):
        with patch.object(qa, "_secret", side_effect=lambda n: SECRET if n == "XIAOMI_API_KEY" else None):
            self.assertEqual(qa.credential("xiaomi"), SECRET)


class CredentialSourceTests(unittest.TestCase):
    def test_copilot_uses_declared_secret_first(self):
        with patch.object(qa, "_secret", side_effect=lambda n: SECRET if n == "GH_TOKEN" else None):
            self.assertEqual(qa.credential("copilot"), SECRET)

    def test_copilot_uses_github_token_second(self):
        with patch.object(qa, "_secret", side_effect=lambda n: SECRET if n == "GITHUB_TOKEN" else None):
            self.assertEqual(qa.credential("copilot"), SECRET)

    def test_no_local_cli_fallback(self):
        with patch.object(qa, "_secret", return_value=None):
            self.assertIsNone(qa.credential("copilot"))
            self.assertIsNone(qa.credential("zai"))


# --- new providers: anthropic / claude-directsdk / gemini / antigravity ------


def make_window(label, used_percent, *, reset_at=None, detail=None, scope="account"):
    return types.SimpleNamespace(
        label=label,
        used_percent=used_percent,
        reset_at=reset_at,
        detail=detail,
        scope=scope,
    )


def make_snapshot(*, windows=(), unavailable_reason=None, provider="anthropic", details=()):
    return types.SimpleNamespace(
        provider=provider,
        source="test",
        fetched_at=None,
        windows=tuple(windows),
        details=tuple(details),
        unavailable_reason=unavailable_reason,
    )


class RecordingOpener:
    """Fake transport that records every request and answers by URL fragment."""

    def __init__(self, responses):
        self.responses = responses
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        for fragment, payload in self.responses.items():
            if fragment in request.full_url:
                if isinstance(payload, BaseException):
                    raise payload
                return FakeResponse(payload)
        raise AssertionError("unexpected URL: " + request.full_url)


def http_error(code: int) -> urllib.error.HTTPError:
    """urllib HTTPError stand-in that does not leak a ResourceWarning at GC."""
    error = urllib.error.HTTPError(
        "https://api.anthropic.com/x", code, "err", email.message.Message(), io.BytesIO(b"")
    )
    error.close()
    return error


def make_profile(name, display_name=""):
    """ProviderProfile stand-in: only ``name``/``display_name`` are consumed."""
    return types.SimpleNamespace(name=name, display_name=display_name)


@contextlib.contextmanager
def swap_modules(**modules):
    """Temporarily replace ``sys.modules`` entries; originals are restored.

    The Hermes runtime IS importable from the test venv, so every test that
    reaches the generic usage source must swap in fakes: a real
    ``list_providers()`` would discover the user's own provider plugins, and
    the real ``refresh_account_usage_async`` would start network fetches. No
    test in this file may touch the network or read the user's credentials.
    """
    saved = {name: sys.modules.get(name) for name in modules}
    for name, module in modules.items():
        sys.modules[name] = module
    try:
        yield
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


@contextlib.contextmanager
def hermes_runtime(profiles, *, snapshots=None, supported=None, stale=False):
    """Fake ``providers``/``agent.account_usage_cache`` for the generic source.

    Yields the list of ``refresh_account_usage_async`` calls (one entry per
    call, each the queued slug list), so a test asserts exactly what was asked
    in the background — and nothing else ever runs.
    """
    snapshots = snapshots or {}
    supported = (lambda slug: True) if supported is None else supported
    refresh_calls: list = []

    providers_mod = types.ModuleType("providers")
    setattr(providers_mod, "list_providers", lambda: list(profiles))
    agent_mod = types.ModuleType("agent")
    cache_mod = types.ModuleType("agent.account_usage_cache")
    setattr(cache_mod, "cached_account_usage", lambda slug: snapshots.get(slug))
    setattr(cache_mod, "has_account_usage", lambda slug: bool(supported(slug)))
    setattr(cache_mod, "snapshot_is_stale", lambda snapshot: bool(stale))
    setattr(
        cache_mod,
        "refresh_account_usage_async",
        lambda slugs: refresh_calls.append(list(slugs)),
    )
    setattr(agent_mod, "account_usage_cache", cache_mod)
    with swap_modules(
        providers=providers_mod,
        agent=agent_mod,
        **{"agent.account_usage_cache": cache_mod},
    ):
        yield refresh_calls


class HookCase(unittest.TestCase):
    """Hook adapters memoise for 60 s: every test starts from a clean memo."""

    def setUp(self):
        qa.clear_hook_memo()
        self.addCleanup(qa.clear_hook_memo)


class AnthropicAdapterTests(HookCase):
    # Built at runtime on purpose: this suite must never carry a contiguous
    # credential-shaped literal (the environment's filter would rewrite it).
    OAUTH_TOKEN = chr(115) + chr(107) + "-ant-oat" + SECRET
    API_KEY = chr(115) + chr(107) + "-ant-api" + SECRET

    def test_snapshot_windows_are_copied_straight_through(self):
        """used_percent is 0..100: 1.0 must stay 1 %, never become 100 %."""
        snapshot = make_snapshot(
            windows=[
                make_window(
                    "Current session",
                    1.0,
                    reset_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
                ),
                make_window("Opus week", 42.5, detail="critical", scope="model"),
                make_window("No data", None),
            ]
        )
        with patch.object(qa, "_fetch_usage_snapshot", return_value=snapshot) as hook:
            card = qa.fetch_anthropic_card(self.OAUTH_TOKEN)
        self.assertEqual(hook.call_count, 1)
        self.assertEqual(card["provider"], "anthropic")
        self.assertEqual(card["label"], "Claude (Anthropic)")
        self.assertTrue(card["active"])
        self.assertEqual(len(card["windows"]), 2)
        session, weekly = card["windows"]
        self.assertEqual(session["used"], 1.0)
        self.assertLess(session["used"], 2)  # the <=1 -> x100 heuristic is forbidden
        self.assertEqual(session["remainingPct"], 99.0)
        self.assertEqual((session["limit"], session["unit"]), (100, "percent"))
        self.assertEqual(session["resetAt"], "2026-12-01T00:00:00Z")
        self.assertEqual(weekly["used"], 42.5)
        self.assertEqual(weekly["remainingPct"], 57.5)
        self.assertEqual(weekly["status"], "critical")
        self.assertNotIn(SECRET, json.dumps(card))

    def test_failed_hook_401_becomes_login_expired(self):
        def fake(slug, on_error: Any = None, api_key: Any = None):
            on_error(http_error(401))
            return None

        with patch.object(qa, "_fetch_usage_snapshot", side_effect=fake):
            card = qa.fetch_anthropic_card(self.OAUTH_TOKEN)
        self.assertFalse(card["active"])
        self.assertEqual(card["error"], "login-expired")
        self.assertEqual(card["windows"][0]["status"], "login-expired")

    def test_failed_hook_surfaces_only_the_exception_type(self):
        def fake(slug, on_error: Any = None, api_key: Any = None):
            on_error(RuntimeError("token=" + SECRET + " leaked in the message"))
            return None

        with patch.object(qa, "_fetch_usage_snapshot", side_effect=fake):
            card = qa.fetch_anthropic_card(self.OAUTH_TOKEN)
        self.assertEqual(card["error"], "RuntimeError")
        self.assertNotIn(SECRET, json.dumps(card))

    def test_api_key_snapshot_is_reported_not_quoted(self):
        snapshot = make_snapshot(
            unavailable_reason="Anthropic account limits are only available for OAuth-backed Claude accounts."
        )
        with patch.object(qa, "_fetch_usage_snapshot", return_value=snapshot):
            card = qa.fetch_anthropic_card(self.API_KEY)
        self.assertFalse(card["active"])
        self.assertEqual(card["error"], "api-key-has-no-quota-endpoint")
        self.assertEqual(card["windows"][0]["status"], "api-key-has-no-quota-endpoint")

    def test_direct_get_fallback_maps_legacy_windows(self):
        """Hook unusable -> GET /api/oauth/usage with the Claude Code headers."""
        opener = RecordingOpener(
            {
                "api/oauth/usage": {
                    "five_hour": {"utilization": 1.0, "resets_at": "2026-12-01T00:00:00Z"},
                    "seven_day": {"utilization": 35.0, "resets_at": "2026-12-07T00:00:00Z"},
                    "seven_day_opus": None,
                }
            }
        )

        def broken_hook(slug, on_error: Any = None, api_key: Any = None):
            raise ImportError("agent is not importable here")

        with patch.object(qa, "_fetch_usage_snapshot", side_effect=broken_hook):
            card = qa.fetch_anthropic_card(self.OAUTH_TOKEN, opener=opener)
        self.assertTrue(card["active"])
        session, week = card["windows"]
        self.assertEqual(session["used"], 1.0)  # never scaled to 100
        self.assertEqual(session["remainingPct"], 99.0)
        self.assertEqual(week["used"], 35.0)
        self.assertEqual(len(opener.requests), 1)
        headers = {key.lower(): value for key, value in opener.requests[0].headers.items()}
        self.assertEqual(headers["authorization"], "Bearer " + self.OAUTH_TOKEN)
        self.assertEqual(headers["anthropic-beta"], "oauth-2025-04-20")
        self.assertEqual(headers["user-agent"], "claude-code/2.1.0")
        self.assertNotIn(SECRET, json.dumps(card))

    def test_direct_get_prefers_limits_and_extra_usage(self):
        opener = RecordingOpener(
            {
                "api/oauth/usage": {
                    "limits": [
                        {
                            "kind": "weekly_scoped",
                            "percent": 12,
                            "severity": "normal",
                            "resets_at": "2026-12-07T00:00:00Z",
                            "scope": {"model": {"display_name": "Fable"}},
                        },
                        {"kind": "weekly_all", "percent": None},
                    ],
                    "extra_usage": {
                        "is_enabled": True,
                        "utilization": None,
                        "used_credits": 12.5,
                        "monthly_limit": 100.0,
                    },
                }
            }
        )
        card = qa.fetch_anthropic(self.OAUTH_TOKEN, opener=opener)
        self.assertTrue(card["active"])
        self.assertEqual([w["label"] for w in card["windows"]], ["Fable week", "Extra usage"])
        self.assertEqual(card["windows"][0]["used"], 12)
        self.assertEqual(card["windows"][0]["status"], "normal")
        self.assertEqual(card["windows"][1]["used"], 12.5)

    def test_direct_get_401_is_login_expired(self):
        opener = RecordingOpener(
            {"api/oauth/usage": http_error(401)}
        )
        with patch.object(qa, "_fetch_usage_snapshot", side_effect=ImportError):
            card = qa.fetch_anthropic_card(self.OAUTH_TOKEN, opener=opener)
        self.assertEqual(card["error"], "login-expired")

    def test_no_credential_at_all_is_explicit(self):
        with patch.object(qa, "_fetch_usage_snapshot", return_value=None), \
             patch.object(qa, "_resolve_anthropic_token_value", return_value=None), \
             patch.object(qa, "_secret", return_value=None):
            card = qa.fetch_anthropic_card(None)
        self.assertFalse(card["active"])
        self.assertEqual(card["error"], "no-credentials")


class ClaudeDirectSDKTests(HookCase):
    SLUG = "claude-subscription-directsdk-experimental"

    def test_provider_id_is_the_full_slug(self):
        snapshot = make_snapshot(
            provider=self.SLUG,
            windows=[make_window("Current week", 32.7, reset_at=datetime(2026, 12, 7, tzinfo=timezone.utc))],
        )
        with patch.object(qa, "_fetch_usage_snapshot", return_value=snapshot) as hook:
            card = qa.fetch_claude_directsdk_card()
        self.assertEqual(hook.call_args.args[0], self.SLUG)
        self.assertEqual(card["provider"], self.SLUG)
        self.assertEqual(card["label"], "Claude DirectSDK")
        self.assertTrue(card["active"])
        window = card["windows"][0]
        self.assertEqual((window["used"], window["limit"], window["remainingPct"]), (32.7, 100, 67.3))
        self.assertEqual(window["unit"], "percent")
        self.assertEqual(window["resetAt"], "2026-12-07T00:00:00Z")

    def test_unavailable_reason_becomes_the_card_reason(self):
        snapshot = make_snapshot(
            provider=self.SLUG, unavailable_reason="no Claude subscription login found (run `claude` and log in)"
        )
        with patch.object(qa, "_fetch_usage_snapshot", return_value=snapshot):
            card = qa.fetch_claude_directsdk_card()
        self.assertFalse(card["active"])
        self.assertIn("no Claude subscription login found", card["error"])
        self.assertEqual(card["windows"][0]["status"], card["error"])

    def test_extra_usage_credit_pot_becomes_a_window(self):
        snapshot = make_snapshot(
            provider=self.SLUG,
            windows=[],
            details=["Extra usage: 181.00 / 20000.00 USD"],
        )
        with patch.object(qa, "_fetch_usage_snapshot", return_value=snapshot):
            card = qa.fetch_claude_directsdk_card()
        self.assertTrue(card["active"])
        window = card["windows"][0]
        self.assertEqual(window["id"], "extra_usage")
        self.assertEqual(window["label"], "Extra usage (USD)")
        self.assertEqual(window["unit"], "usd")
        self.assertEqual((window["used"], window["limit"]), (1.81, 200.0))
        self.assertAlmostEqual(window["remainingPct"], 99.09, places=2)

    def test_hook_failure_without_reason_is_explicit(self):
        with patch.object(qa, "_fetch_usage_snapshot", return_value=None):
            card = qa.fetch_claude_directsdk_card()
        self.assertFalse(card["active"])
        self.assertEqual(card["error"], "no-quota-source")

    def test_hook_exception_surfaces_type_name_only(self):
        with patch.object(qa, "_fetch_usage_snapshot", side_effect=OSError("leaked " + SECRET)):
            card = qa.fetch_claude_directsdk_card()
        self.assertEqual(card["error"], "OSError")
        self.assertNotIn(SECRET, json.dumps(card))


class GeminiAdapterTests(HookCase):
    REFRESH = "test-refresh-" + SECRET
    ACCESS = "test-access-" + SECRET

    @staticmethod
    def _responses(*, load=None, quota=None, token=None):
        return {
            "googleapis.com/token": token or {"access_token": "test-access-" + SECRET, "expires_in": 3600},
            "loadCodeAssist": load
            if load is not None
            else {
                "currentTier": {"id": "standard-tier", "name": "Standard"},
                "cloudaicompanionProject": "proj-1",
            },
            "retrieveUserQuota": quota
            if quota is not None
            else {
                "buckets": [
                    {"modelId": "gemini-3.5-pro", "remainingFraction": 0.25, "resetTime": "2026-08-22T00:00:00Z"},
                    {"modelId": "broken", "remainingFraction": 5},
                    "not-a-bucket",
                ]
            },
        }

    def test_refresh_then_buckets_map_to_windows(self):
        opener = RecordingOpener(self._responses())
        card = qa.fetch_gemini(self.REFRESH, opener=opener)
        self.assertTrue(card["active"])
        self.assertEqual(card["provider"], "gemini")
        self.assertEqual(card["label"], "Gemini")
        self.assertEqual(len(card["windows"]), 1)
        window = card["windows"][0]
        self.assertEqual((window["id"], window["label"]), ("gemini-3.5-pro", "gemini-3.5-pro"))
        self.assertEqual((window["used"], window["limit"], window["remainingPct"]), (75.0, 100, 25.0))
        self.assertEqual(window["unit"], "percent")
        self.assertEqual(window["resetAt"], "2026-08-22T00:00:00Z")
        self.assertEqual(window["status"], "Standard")

        self.assertEqual(len(opener.requests), 3)
        token_request = opener.requests[0]
        self.assertTrue(token_request.full_url.startswith("https://oauth2.googleapis.com/token"))
        body = token_request.data.decode("utf-8")
        self.assertIn("grant_type=refresh_token", body)
        self.assertIn(qa.GEMINI_CLIENT_ID, body)
        self.assertIn(urllib.parse.quote(self.REFRESH), body)
        for request in opener.requests[1:]:
            headers = {key.lower(): value for key, value in request.headers.items()}
            self.assertEqual(headers["authorization"], "Bearer " + self.ACCESS)
            self.assertNotIn(self.REFRESH, request.data.decode("utf-8"))
        self.assertNotIn(SECRET, json.dumps(card))

    def test_refresh_response_with_rotated_token_is_ignored(self):
        """Google does not rotate on refresh; a new refresh_token is never stored."""
        rotated = "rotated-" + SECRET
        opener = RecordingOpener(
            self._responses(token={"access_token": "test-access-" + SECRET, "refresh_token": rotated})
        )
        card = qa.fetch_gemini(self.REFRESH, opener=opener)
        self.assertTrue(card["active"])
        self.assertEqual(len(opener.requests), 3)  # refresh, load, quota — no extra call
        self.assertNotIn(rotated, json.dumps(card))

    def test_api_key_only_has_no_quota_endpoint(self):
        card = qa.fetch_gemini(None, api_key="AIza" + SECRET)
        self.assertFalse(card["active"])
        self.assertEqual(card["error"], "api-key-has-no-quota-endpoint")
        self.assertNotIn(SECRET, json.dumps(card))

    def test_no_credential_is_explicit(self):
        card = qa.fetch_gemini(None, opener=RecordingOpener({}))
        self.assertFalse(card["active"])
        self.assertEqual(card["error"], "no-credentials")

    def test_refresh_failure_is_a_reason_card(self):
        opener = RecordingOpener({"googleapis.com/token": urllib.error.URLError("refused")})
        card = qa.fetch_gemini(self.REFRESH, opener=opener)
        self.assertFalse(card["active"])
        self.assertEqual(card["error"], "token-refresh-failed")

    def test_free_tier_is_retired(self):
        for load in (
            {"currentTier": {"id": "free-tier", "name": "Free"}},
            {"currentTier": {"id": "standard-tier", "name": "Standard"},
             "ineligibleTiers": [{"tierId": "free-tier", "reasonCode": "UNSUPPORTED_CLIENT"}]},
        ):
            opener = RecordingOpener(self._responses(load=load))
            card = qa.fetch_gemini(self.REFRESH, opener=opener)
            self.assertEqual(card["error"], "free-tier-retired")
            self.assertFalse(card["active"])

    def test_no_buckets_is_consumer_tier_deprecated(self):
        opener = RecordingOpener(self._responses(quota={}))
        card = qa.fetch_gemini(self.REFRESH, opener=opener)
        self.assertFalse(card["active"])
        self.assertEqual(card["error"], "consumer-tier-deprecated")

    def test_module_never_reads_or_writes_another_tools_login(self):
        source = ADAPTER_FILE.read_text(encoding="utf-8")
        for banned in ("oauth_creds", "credentials.json", ".gemini", "keychain", "write_text", "os.replace"):
            self.assertNotIn(banned, source)


class AntigravityAdapterTests(HookCase):
    def test_without_a_registered_provider(self):
        with patch.object(qa, "_provider_registered", return_value=False):
            card = qa.fetch_antigravity_card()
        self.assertFalse(card["active"])
        self.assertEqual(card["error"], "no-antigravity-provider")
        self.assertEqual(card["windows"][0]["status"], "no-antigravity-provider")

    def test_first_registered_slug_is_used(self):
        snapshot = make_snapshot(
            provider="antigravity-oauth",
            windows=[make_window("Gemini (Weekly)", 67.0, reset_at=datetime(2026, 12, 7, tzinfo=timezone.utc))],
        )
        with patch.object(
            qa, "_provider_registered", side_effect=lambda slug: slug == "antigravity-oauth"
        ), patch.object(qa, "_fetch_usage_snapshot", return_value=snapshot) as hook:
            card = qa.fetch_antigravity_card()
        self.assertEqual(hook.call_args.args[0], "antigravity-oauth")
        self.assertEqual(card["provider"], "antigravity")
        self.assertEqual(card["label"], "Antigravity")
        self.assertTrue(card["active"])
        window = card["windows"][0]
        self.assertEqual((window["used"], window["remainingPct"]), (67.0, 33.0))
        self.assertEqual(window["unit"], "percent")

    def test_snapshot_reason_is_carried_verbatim(self):
        snapshot = make_snapshot(unavailable_reason="agy is signed out")
        with patch.object(qa, "_provider_registered", side_effect=lambda slug: slug.endswith("directsdk")), \
             patch.object(qa, "_fetch_usage_snapshot", return_value=snapshot):
            card = qa.fetch_antigravity_card()
        self.assertFalse(card["active"])
        self.assertEqual(card["error"], "agy is signed out")

    def test_registered_but_without_windows_is_explicit(self):
        with patch.object(qa, "_provider_registered", side_effect=lambda slug: True), \
             patch.object(qa, "_fetch_usage_snapshot", return_value=make_snapshot(windows=())):
            card = qa.fetch_antigravity_card()
        self.assertEqual(card["error"], "no-antigravity-provider")


class HermesReportedUsageTests(unittest.TestCase):
    """collect_hermes_usage_cards(): cache-only, background refresh, no network.

    Every test swaps in fake ``providers``/``agent.account_usage_cache`` modules
    (see ``hermes_runtime``): the real runtime is importable from the test venv
    and must never be reached from here.
    """

    def test_fresh_snapshot_becomes_a_card(self):
        snapshot = make_snapshot(
            provider="openai-codex",
            windows=[
                make_window("Current week", 63.4, reset_at=datetime(2026, 12, 7, tzinfo=timezone.utc)),
                make_window("Opus week", 1.0, detail="critical", scope="model"),
                make_window("No data", None),
            ],
        )
        native = make_snapshot(windows=[make_window("Weekly", 7)])
        profiles = [make_profile("openai-codex", "Codex"), make_profile("native-provider")]
        with hermes_runtime(
            profiles, snapshots={"openai-codex": snapshot, "native-provider": native}
        ) as calls:
            cards = qa.collect_hermes_usage_cards()
        self.assertEqual([card["provider"] for card in cards], ["openai-codex", "native-provider"])
        codex, bare = cards
        self.assertEqual((codex["id"], codex["label"]), ("openai-codex", "Codex"))
        self.assertTrue(codex["active"])
        week, opus = codex["windows"]
        self.assertEqual(week["label"], "Current week")
        self.assertEqual((week["used"], week["limit"], week["remainingPct"]), (63.4, 100, 36.6))
        self.assertEqual((week["unit"], week["resetAt"]), ("percent", "2026-12-07T00:00:00Z"))
        self.assertNotIn("status", week)  # plain account window: no invented status
        self.assertEqual((opus["used"], opus["remainingPct"]), (1.0, 99.0))  # never ×100 (#145660)
        self.assertEqual(opus["status"], "critical")
        self.assertEqual((bare["label"], bare["windows"][0]["used"]), ("native-provider", 7))
        self.assertEqual(calls, [])  # everything fresh: nothing asked in the background

    def test_partially_fresh_mixes_cards_and_one_refresh_queue(self):
        profiles = [make_profile("openai-codex", "Codex"), make_profile("antigravity", "Antigravity")]
        snapshots = {"openai-codex": make_snapshot(windows=[make_window("Current week", 25)])}
        with hermes_runtime(profiles, snapshots=snapshots) as calls:
            cards = qa.collect_hermes_usage_cards()
        self.assertEqual([card["provider"] for card in cards], ["openai-codex"])
        self.assertEqual(calls, [["antigravity"]])  # missing snapshot: queued, never probed

    def test_missing_or_stale_snapshots_only_queue_a_background_refresh(self):
        profiles = [make_profile("openai-codex", "Codex"), make_profile("antigravity", "Antigravity")]
        stale_snapshot = make_snapshot(windows=[make_window("Weekly", 40)])
        with hermes_runtime(
            profiles, snapshots={"antigravity": stale_snapshot}, stale=True
        ) as calls:
            cards = qa.collect_hermes_usage_cards()
        self.assertEqual(cards, [])  # stale numbers are never shown as live
        self.assertEqual(calls, [["openai-codex", "antigravity"]])  # ONE call, both slugs queued

    def test_provider_without_usage_support_is_ignored(self):
        with hermes_runtime(
            [make_profile("deepseek", "DeepSeek")], supported=lambda slug: False
        ) as calls:
            cards = qa.collect_hermes_usage_cards()
        self.assertEqual(cards, [])
        self.assertEqual(calls, [])  # no fetcher: asking for a refresh would be pointless

    def test_snapshot_with_only_details_maps_the_credit_pot(self):
        slug = "claude-subscription-directsdk-experimental"
        snapshot = make_snapshot(
            provider=slug, windows=[], details=["Extra usage: 181.00 / 20000.00 USD"]
        )
        with hermes_runtime(
            [make_profile(slug, "Claude DirectSDK")], snapshots={slug: snapshot}
        ) as calls:
            cards = qa.collect_hermes_usage_cards()
        self.assertEqual(len(cards), 1)
        window = cards[0]["windows"][0]
        self.assertEqual((window["id"], window["label"], window["unit"]),
                         ("extra_usage", "Extra usage (USD)", "usd"))
        self.assertEqual((window["used"], window["limit"]), (1.81, 200.0))
        self.assertEqual(calls, [])

    def test_enabled_selection_gates_the_panel_providers_only(self):
        """The gear rules its own providers; a slug the gear cannot list
        (Codex, another plugin's directsdk) appears with a fresh reading."""
        profiles = [
            make_profile("deepseek", "DeepSeek"),       # managed, enabled
            make_profile("antigravity", "Antigravity"),  # managed, NOT enabled
            make_profile("openai-codex", "Codex"),       # unknown to the panel
        ]
        snapshots = {
            profile.name: make_snapshot(windows=[make_window("Weekly", 10)])
            for profile in profiles
        }
        with hermes_runtime(profiles, snapshots=snapshots) as calls:
            cards = qa.collect_hermes_usage_cards(enabled=["deepseek"])
        self.assertEqual([card["provider"] for card in cards], ["deepseek", "openai-codex"])
        self.assertEqual(calls, [])

    def test_hidden_reported_provider_is_never_shown_or_refreshed(self):
        profiles = [make_profile("antigravity-subscription-directsdk", "Antigravity Subscription DirectSDK"),
                    make_profile("openai-codex", "Codex")]
        snapshots = {"openai-codex": make_snapshot(windows=[make_window("Weekly", 10)])}
        with hermes_runtime(profiles, snapshots=snapshots) as calls:
            cards = qa.collect_hermes_usage_cards(
                enabled=["deepseek"], hidden=["antigravity-subscription-directsdk"])
        self.assertEqual([card["provider"] for card in cards], ["openai-codex"])
        self.assertEqual(calls, [])  # the hidden slug is not even queued for a refresh

    def test_reported_providers_are_listed_for_the_gear(self):
        profiles = [make_profile("deepseek", "DeepSeek"),  # has an adapter: not repeated
                    make_profile("antigravity-subscription-directsdk", "Antigravity Subscription DirectSDK")]
        with hermes_runtime(profiles):
            listed = qa.reported_providers()
            rows = {row["id"]: row for row in qa.provider_status()}
        self.assertEqual(listed, [("antigravity-subscription-directsdk", "Antigravity Subscription DirectSDK")])
        self.assertEqual(rows["antigravity-subscription-directsdk"]["source"], "hermes")
        self.assertTrue(rows["antigravity-subscription-directsdk"]["hasCredential"])

    def test_collect_direct_cards_respects_enabled_for_generic_cards(self):
        profiles = [make_profile("antigravity", "Antigravity"), make_profile("openai-codex", "Codex")]
        snapshots = {
            profile.name: make_snapshot(windows=[make_window("Weekly", 10)])
            for profile in profiles
        }
        with hermes_runtime(profiles, snapshots=snapshots), \
             patch.object(qa, "ADAPTERS", ()):
            cards, _notes = qa.collect_direct_cards(enabled=["deepseek"])
        self.assertEqual([card["provider"] for card in cards], ["openai-codex"])

    def test_specific_adapters_win_the_dedupe(self):
        def anthropic_adapter(token, opener=None, **kwargs):
            return qa._card(
                "anthropic",
                "Claude (Anthropic)",
                [qa._window("session", "Current session",
                            used=40, limit=100, remaining_pct=60, unit="percent")],
                active=True,
                plan="adapter-path",
            )

        profiles = [make_profile("anthropic", "Claude (Anthropic)"),
                    make_profile("openai-codex", "Codex")]
        snapshots = {
            "anthropic": make_snapshot(windows=[make_window("Current session", 99)]),
            "openai-codex": make_snapshot(windows=[make_window("Current week", 12)]),
        }
        with hermes_runtime(profiles, snapshots=snapshots), \
             patch.object(qa, "ADAPTERS", (("anthropic", "Claude (Anthropic)", anthropic_adapter),)):
            cards, notes = qa.collect_direct_cards()
        self.assertEqual([card["provider"] for card in cards], ["anthropic", "openai-codex"])
        by_id = {card["provider"]: card for card in cards}
        self.assertEqual(by_id["anthropic"]["plan"], "adapter-path")  # the adapter's card survived
        self.assertEqual(by_id["anthropic"]["windows"][0]["used"], 40)  # NOT the snapshot's 99
        self.assertEqual(by_id["openai-codex"]["windows"][0]["used"], 12)
        self.assertTrue(any("Direct provider quota: Claude (Anthropic), Codex" in note for note in notes))

    def test_runtime_import_failure_degrades_to_no_cards(self):
        with swap_modules(providers=types.ModuleType("providers")):  # no list_providers
            self.assertEqual(qa.collect_hermes_usage_cards(), [])

        def deepseek_adapter(token, opener=None, **kwargs):
            return qa._card(
                "deepseek", "DeepSeek",
                [qa._window("usd", "USD balance", remaining=3, unit="USD")], active=True,
            )

        # The rest of the snapshot does not depend on this source.
        with swap_modules(providers=types.ModuleType("providers")), \
             patch.object(qa, "ADAPTERS", (("deepseek", "DeepSeek", deepseek_adapter),)), \
             patch.object(qa, "credential", lambda provider: SECRET):
            cards, notes = qa.collect_direct_cards()
        self.assertEqual([card["provider"] for card in cards], ["deepseek"])
        self.assertTrue(any("Direct provider quota: DeepSeek" in note for note in notes))

    def test_runtime_exception_never_breaks_the_batch(self):
        providers_mod = types.ModuleType("providers")

        def broken_registry():
            raise RuntimeError("provider registry exploded")

        setattr(providers_mod, "list_providers", broken_registry)
        with swap_modules(providers=providers_mod):
            self.assertEqual(qa.collect_hermes_usage_cards(), [])


class HookMemoTests(HookCase):
    def test_two_calls_invoke_the_hook_once(self):
        snapshot = make_snapshot(windows=[make_window("Weekly", 10.0)])
        with patch.object(qa, "_fetch_usage_snapshot", return_value=snapshot) as hook:
            first = qa.fetch_claude_directsdk_card()
            second = qa.fetch_claude_directsdk_card()
        self.assertEqual(hook.call_count, 1)
        self.assertEqual(first["windows"], second["windows"])
        qa.clear_hook_memo()
        with patch.object(qa, "_fetch_usage_snapshot", return_value=snapshot) as hook:
            qa.fetch_claude_directsdk_card()
        self.assertEqual(hook.call_count, 1)

    def test_memo_returns_independent_copies(self):
        snapshot = make_snapshot(windows=[make_window("Weekly", 10.0)])
        with patch.object(qa, "_fetch_usage_snapshot", return_value=snapshot):
            first = qa.fetch_claude_directsdk_card()
            first["windows"][0]["used"] = 99.0
            second = qa.fetch_claude_directsdk_card()
        self.assertEqual(second["windows"][0]["used"], 10.0)

    def test_anthropic_hook_is_memoised_too(self):
        snapshot = make_snapshot(windows=[make_window("Current week", 5.0)])
        with patch.object(qa, "_fetch_usage_snapshot", return_value=snapshot) as hook:
            qa.fetch_anthropic_card("oauth-" + SECRET)
            qa.fetch_anthropic_card("oauth-" + SECRET)
        self.assertEqual(hook.call_count, 1)


class ProviderStatusTests(unittest.TestCase):
    """provider_status(): local only, names never values, stable reason codes."""

    def setUp(self):
        for name, value in (
            ("_secret", lambda *_: None),
            ("_anthropic_pool_has_credential", lambda: False),
            ("_provider_registered", lambda *_: False),
            ("_claude_cli_available", lambda: False),
        ):
            patcher = patch.object(qa, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _row(self, provider_id, rows=None):
        rows = qa.provider_status() if rows is None else rows
        return next(row for row in rows if row["id"] == provider_id)

    def test_registry_and_adapters_stay_in_sync(self):
        self.assertEqual([name for name, _l, _f in qa.ADAPTERS], list(qa.PROVIDER_IDS))
        self.assertEqual(
            [label for _n, label, _f in qa.ADAPTERS],
            [entry["label"] for entry in qa.PROVIDERS],
        )
        self.assertEqual(
            qa.HOOK_PROVIDERS,
            {"anthropic", "claude-subscription-directsdk-experimental", "antigravity"},
        )

    def test_rows_cover_every_provider_with_stable_reasons(self):
        with patch.object(qa, "reported_providers", return_value=[]):  # host runtime may list real ones
            rows = qa.provider_status()
        self.assertEqual([row["id"] for row in rows], list(qa.PROVIDER_IDS))
        self.assertTrue(all(row["hasCredential"] is False for row in rows))
        self.assertEqual(self._row("anthropic", rows)["reason"], "no-credentials")
        self.assertEqual(
            self._row("claude-subscription-directsdk-experimental", rows)["reason"], "no-provider"
        )
        self.assertEqual(self._row("gemini", rows)["reason"], "no-credentials")
        self.assertEqual(self._row("antigravity", rows)["reason"], "no-antigravity-provider")
        self.assertNotIn("reason", self._row("deepseek", rows))  # legacy rows carry no reason
        self.assertEqual(self._row("gemini", rows)["env"], ["GEMINI_OAUTH_REFRESH_TOKEN"])
        self.assertEqual(self._row("claude-subscription-directsdk-experimental", rows)["env"], [])

    def test_anthropic_declared_token_or_pool_credential(self):
        with patch.object(
            qa, "_secret", side_effect=lambda n: SECRET if n == "CLAUDE_CODE_OAUTH_TOKEN" else None
        ):
            row = self._row("anthropic")
        self.assertTrue(row["hasCredential"])
        self.assertNotIn("reason", row)

        with patch.object(
            qa, "_secret", side_effect=lambda n: SECRET if n == "ANTHROPIC_TOKEN" else None
        ):
            self.assertTrue(self._row("anthropic")["hasCredential"])

        with patch.object(qa, "_secret", lambda *_: None), \
             patch.object(qa, "_anthropic_pool_has_credential", lambda: True):
            row = self._row("anthropic")
        self.assertTrue(row["hasCredential"])
        self.assertNotIn("reason", row)
        self.assertNotIn(SECRET, json.dumps(qa.provider_status()))

    def test_claude_directsdk_needs_registration_and_binary(self):
        slug = qa.CLAUDE_DIRECTSDK_PROVIDER
        with patch.object(qa, "_provider_registered", lambda candidate: candidate == slug), \
             patch.object(qa, "_claude_cli_available", lambda: True):
            row = self._row(slug)
        self.assertTrue(row["hasCredential"])
        self.assertNotIn("reason", row)

        with patch.object(qa, "_provider_registered", lambda candidate: candidate == slug), \
             patch.object(qa, "_claude_cli_available", lambda: False):
            row = self._row(slug)
        self.assertFalse(row["hasCredential"])
        self.assertEqual(row["reason"], "no-claude-binary")

        with patch.object(qa, "_provider_registered", lambda *_: False), \
             patch.object(qa, "_claude_cli_available", lambda: True):
            row = self._row(slug)
        self.assertFalse(row["hasCredential"])
        self.assertEqual(row["reason"], "no-provider")

    def test_gemini_refresh_token_beats_api_key_reason(self):
        with patch.object(
            qa, "_secret", side_effect=lambda n: SECRET if n == "GEMINI_OAUTH_REFRESH_TOKEN" else None
        ):
            row = self._row("gemini")
        self.assertTrue(row["hasCredential"])
        self.assertNotIn("reason", row)

        for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            with patch.object(qa, "_secret", side_effect=lambda n, _v=name: SECRET if n == _v else None):
                row = self._row("gemini")
            self.assertFalse(row["hasCredential"])
            self.assertEqual(row["reason"], "api-key-has-no-quota-endpoint")

        with patch.object(qa, "_secret", lambda *_: None):
            row = self._row("gemini")
        self.assertFalse(row["hasCredential"])
        self.assertEqual(row["reason"], "no-credentials")

    def test_antigravity_needs_a_registered_slug(self):
        with patch.object(qa, "_provider_registered", lambda slug: slug in qa.ANTIGRAVITY_SLUGS):
            row = self._row("antigravity")
        self.assertTrue(row["hasCredential"])
        self.assertNotIn("reason", row)

        with patch.object(qa, "_provider_registered", lambda slug: slug not in qa.ANTIGRAVITY_SLUGS):
            row = self._row("antigravity")
        self.assertFalse(row["hasCredential"])
        self.assertEqual(row["reason"], "no-antigravity-provider")


class CollectHookTests(HookCase):
    def test_hook_providers_run_without_a_credential(self):
        # hermes_runtime([]): the generic source sees no providers -> no network.
        with hermes_runtime([]), \
             patch.object(qa, "credential", lambda provider: None), \
             patch.object(qa, "_secret", lambda *_: None), \
             patch.object(qa, "_fetch_usage_snapshot", return_value=None) as hook, \
             patch.object(qa, "_provider_registered", return_value=False):
            cards, _notes = qa.collect_direct_cards()
        self.assertEqual(
            [card["provider"] for card in cards],
            ["anthropic", "claude-subscription-directsdk-experimental", "antigravity"],
        )
        self.assertTrue(all(card["active"] is False for card in cards))
        errors = {card["provider"]: card["error"] for card in cards}
        self.assertEqual(errors["anthropic"], "no-credentials")
        self.assertEqual(errors["claude-subscription-directsdk-experimental"], "no-quota-source")
        self.assertEqual(errors["antigravity"], "no-antigravity-provider")
        self.assertEqual(hook.call_count, 2)  # anthropic + claude; antigravity never registers

    def test_enabled_selection_still_gates_hooks(self):
        # hermes_runtime([]): the generic source sees no providers -> no network.
        with hermes_runtime([]), \
             patch.object(qa, "credential", lambda provider: None), \
             patch.object(qa, "_fetch_usage_snapshot", side_effect=AssertionError("no probe expected")) as hook, \
             patch.object(qa, "_provider_registered", side_effect=AssertionError("no probe expected")) as registered:
            cards, _notes = qa.collect_direct_cards(enabled=["deepseek"])
        self.assertEqual(cards, [])
        hook.assert_not_called()
        registered.assert_not_called()


class CollectBudgetTests(HookCase):
    def test_slow_hook_becomes_a_timeout_card(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def slow(token, opener=None, **kwargs):
            release.wait(5.0)
            return {"id": "antigravity", "provider": "antigravity", "label": "Antigravity",
                    "active": True, "windows": []}

        adapters = (("antigravity", "Antigravity", slow),)
        started = time.monotonic()
        # hermes_runtime([]): the generic source sees no providers -> no network.
        with hermes_runtime([]), \
             patch.object(qa, "ADAPTERS", adapters), \
             patch.object(qa, "credential", lambda provider: None), \
             patch.object(qa, "COLLECT_BUDGET_S", 0.2):
            cards, notes = qa.collect_direct_cards()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["error"], "timeout")
        self.assertEqual(cards[0]["windows"][0]["status"], "timeout")
        self.assertTrue(any("timeout" in note for note in notes))


if __name__ == "__main__":
    unittest.main()
