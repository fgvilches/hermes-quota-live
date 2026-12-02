"""Tests for direct provider quota adapters (all HTTP is faked; no secrets)."""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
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
        with patch.object(qa, "_secret", side_effect=lambda n: SECRET if n == "DEEPSEEK_API_KEY" else None):
            rows = qa.provider_status()
        self.assertEqual([row["id"] for row in rows], list(qa.PROVIDER_IDS))
        deepseek = next(row for row in rows if row["id"] == "deepseek")
        self.assertTrue(deepseek["hasCredential"])
        self.assertEqual(deepseek["env"], ["DEEPSEEK_API_KEY"])
        self.assertFalse(next(row for row in rows if row["id"] == "zai")["hasCredential"])
        self.assertNotIn(SECRET, json.dumps(rows))

    def test_collect_respects_the_enabled_selection(self):
        opener = opener_for({"user/balance": {"is_available": True, "balance_infos": [{"currency": "USD", "total_balance": "3"}]}})
        with patch.object(qa, "credential", lambda provider: SECRET), patch.object(
            qa, "_workspace_id", lambda: None
        ):
            cards, notes = qa.collect_direct_cards(opener=opener, enabled=["deepseek"])
        self.assertEqual([card["provider"] for card in cards], ["deepseek"])
        self.assertTrue(any("Direct provider quota: DeepSeek" in note for note in notes))

    def test_collect_direct_cards_is_sanitized(self):
        responses = {
            "user/balance": {
                "is_available": True,
                "balance_infos": [{"currency": "USD", "total_balance": "1.00"}],
            },
            "zen/go/v1/usage": {"usage": {"rolling": {"percent": 5}}},
            "api/v1/key": {"data": {"free_model_daily_requests": {"used": 1, "limit": 50}}},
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
        }
        opener = opener_for(responses)
        with patch.object(qa, "credential", lambda provider: SECRET), patch.object(
            qa, "_workspace_id", lambda: None
        ), patch.object(qa, "_codex_snapshot", lambda: None):
            cards, notes = qa.collect_direct_cards(opener=opener)
        self.assertEqual(
            [card["provider"] for card in cards],
            ["deepseek", "opencode-go", "openrouter", "copilot", "zai", "codex"],
        )
        self.assertFalse(next(card for card in cards if card["provider"] == "zai")["active"])
        rendered = json.dumps({"cards": cards, "notes": notes})
        self.assertNotIn(SECRET, rendered)
        self.assertTrue(any("Direct provider quota" in note for note in notes))


    # --- Codex (ChatGPT plan) ----------------------------------------------

    CODEX_SNAPSHOT = SimpleNamespace(
        provider="openai-codex",
        source="usage_api",
        title="Account limits",
        plan="Prolite",
        unavailable_reason=None,
        windows=(
            SimpleNamespace(
                label="Weekly",
                used_percent=0.0,
                reset_at=datetime(2026, 12, 9, 13, 11, 55, tzinfo=timezone.utc),
                detail=None,
            ),
        ),
        details=("You have 2 resets banked - use /usage reset to activate",),
    )

    def test_codex_maps_plan_windows(self):
        with patch.object(qa, "_codex_snapshot", lambda: self.CODEX_SNAPSHOT):
            card = qa.fetch_codex(SECRET)
        self.assertEqual(card["provider"], "codex")
        self.assertEqual(card["plan"], "Prolite")
        self.assertEqual([w["id"] for w in card["windows"]], ["weekly"])
        window = card["windows"][0]
        self.assertEqual(window["used"], 0)
        self.assertEqual(window["limit"], 100)
        self.assertEqual(window["remainingPct"], 100)
        self.assertEqual(window["resetAt"], "2026-12-09T13:11:55Z")
        self.assertIn("2 resets banked", window["note"])

    def test_codex_skips_windows_the_api_did_not_measure(self):
        snapshot = SimpleNamespace(
            plan=None,
            unavailable_reason=None,
            details=(),
            windows=(
                SimpleNamespace(label="5 h", used_percent=None, reset_at=None, detail=None),
            ),
        )
        with patch.object(qa, "_codex_snapshot", lambda: snapshot):
            card = qa.fetch_codex(SECRET)
        self.assertEqual(card["windows"], [])
        self.assertFalse(card["active"])
        self.assertIn("no Codex windows", card["error"])

    def test_codex_without_a_login_is_inactive(self):
        with patch.object(qa, "_codex_snapshot", lambda: None):
            card = qa.fetch_codex(SECRET)
        self.assertFalse(card["active"])
        self.assertIn("no Codex credentials", card["error"])

    def test_codex_credential_is_the_stored_login(self):
        with patch.object(qa, "codex_login", lambda: SECRET):
            self.assertEqual(qa.credential("codex"), SECRET)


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


if __name__ == "__main__":
    unittest.main()
