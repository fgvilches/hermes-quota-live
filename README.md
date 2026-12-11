# hermes-quota-live

A **real quota** panel inside the Hermes desktop app, fed by the official APIs of the
providers Hermes already uses.

### New in this release

- **Pin the status bar chip**: the `Usage N%` chip can follow any window you choose (e.g.
  Claude's current session) from the **Status bar** selector or the `pin` toggle next to each
  window. "Highest usage (auto)" stays the default. Clicking the chip opens the panel and
  clicking it again minimizes it.
- **Every card can be switched off**: providers Hermes reports usage for (Codex, other plugins'
  DirectSDK logins such as Antigravity Subscription DirectSDK) are now listed in the gear, so
  unchecking them hides their card and stops their refresh.
- Provider initials render as a fixed circle, and `scripts/verify.sh` finds Hermes' own python.

![Quota & Usage panel](docs/screenshots/vista-usado.png)

## What it shows

| Provider | Source | Card |
|---|---|---|
| DeepSeek | `/user/balance` → account balance in USD/CNY | balance, no fake percentage |
| Xiaomi MiMo | `/v1/platform/token_plan` (`token-plan-cn` / `token-plan-sgp`) → Token Plan credits | credits + period end |
| OpenCode Go | `/zen/go/v1/usage` + `/console/api/go/status` → 5 h / 7 d / 30 d windows in USD | percentages or USD |
| OpenRouter | `/api/v1/key` → budgets and daily requests for free models | USD / requests |
| GitHub Copilot | `/copilot_internal/user` → chat and completions credits | credits |
| Z.ai GLM | `/api/monitor/usage/quota/limit` → only with a Coding Plan | percentages |
| Claude (Anthropic) | Hermes' own account-usage fetcher (OAuth login), or `GET /api/oauth/usage` with the declared `CLAUDE_CODE_OAUTH_TOKEN`/`ANTHROPIC_TOKEN` | session/week/extra-usage percentages |
| Claude DirectSDK | Claude Code's own `get_usage` control request through the registered provider hook | percentages |
| Gemini | Code Assist `loadCodeAssist` + `retrieveUserQuota` with the declared `GEMINI_OAUTH_REFRESH_TOKEN` | per-model percentages |
| Antigravity | the first registered Antigravity provider hook (`antigravity-subscription-directsdk`, `antigravity-oauth`, `antigravity`) | percentages |
| Hermes-reported providers | Hermes' own usage cache (`model.options` → `agent.account_usage_cache`), read-only, never a network wait | percentages |
| Local usage | `~/.hermes/state.db`, read-only → analytics and models | no card |

Only the services you have are shown: a provider is queried while it has a credential
and is enabled, and a provider whose API answers "no plan / no subscription" is hidden
instead of showing an empty card. The four subscription providers (Claude, Claude
DirectSDK, Gemini, Antigravity) do not carry a secret of their own: they run through
Hermes' own account-usage hooks, and when they cannot produce numbers they answer with
a **reason card** (`no-credentials`, `api-key-has-no-quota-endpoint`,
`no-claude-binary`, `no-antigravity-provider`, `login-expired`, `timeout`, …) so the
gear dialog can say exactly why a service is missing. An AI Studio API key
(`GEMINI_API_KEY`/`GOOGLE_API_KEY`) has no quota endpoint at all; the panel says so
instead of inventing a percentage.

The gear icon in the pane lists every provider, what was detected (`connected`,
`no key (VAR)`, the provider's own error, or the reason above) and lets you uncheck
the ones you do not own — unchecked providers are never queried. The selection is
stored per profile in `~/.hermes/quota-live-prefs.json`.

NVIDIA does not expose a quota API; no provider gets invented windows.

### Hermes-reported providers

Any provider Hermes itself already publishes usage for in `model.options`
appears automatically — including Codex, credential pools and other plugins'
directsdk logins, and native subscription providers. These cards come from
Hermes' in-process usage cache only: the panel never waits on the network for
them, and a missing or stale reading is queued for a background refresh so it
shows up on a later poll. The gear's selection still rules the providers it
lists; a provider the gear cannot list is shown whenever Hermes has a fresh
reading.

## Layout

```
plugin.yaml              # Hermes plugin manifest
__init__.py              # agent-side entrypoint
dashboard/               # HTTP backend mounted at /api/plugins/hermes-quota-live
  manifest.json
  plugin_api.py
  quota_adapters.py
desktop/plugin.js        # desktop pane, tabs and status chip (plugin SDK)
docs/                    # setup, providers and catalog notes
scripts/                 # install.sh / verify.sh
tests/                   # 81 tests, no secrets and no live HTTP
```

## Quick start

See [docs/SETUP.md](docs/SETUP.md). In short:

```sh
./scripts/install.sh
# ⌘K → Reload desktop plugins
```

The `Usage N%` chip appears in the status bar (a balance like `$9.35` when that is the
only data available); click it to open the panel. Percentages default to the **Used**
view and can be switched to **Free** from the header.

## Privacy

Credentials are resolved only through Hermes' secret resolver (`agent.secret_scope`)
for the variables declared in `plugin.yaml` (`optional_env`) and are sent solely to
each provider's official host. No credential-store file, `.env` file, or other tool's
login is ever read; the Antigravity and Claude DirectSDK cards reuse Hermes' own
account-usage hooks instead of touching another app's login, and Gemini is fed only
by the refresh token you declare — never by another CLI's stored credentials. OAuth
tokens are refreshed **in memory and never written back**; a slow hook is cut off
after ~9 s; `provider_status` checks (credential present? CLI installed? provider
registered?) are local and touch no network. Values are never printed or persisted,
and the panel has no telemetry of its own.

## Tests

```sh
./scripts/verify.sh
```

## License

MIT. See [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md) for attribution of the original UI.
