# hermes-quota-live

A **real quota** panel inside the Hermes desktop app, fed by the official APIs of the
providers Hermes already uses.

![Used-view detail](docs/screenshots/vista-usado.png)

## What it shows

| Provider | Source | Card |
|---|---|---|
| DeepSeek | `/user/balance` → account balance in USD/CNY | balance, no fake percentage |
| Xiaomi MiMo | `/v1/platform/token_plan` (`token-plan-cn` / `token-plan-sgp`) → Token Plan credits | credits + period end |
| OpenCode Go | `/zen/go/v1/usage` + `/console/api/go/status` → 5 h / 7 d / 30 d windows in USD | percentages or USD |
| OpenRouter | `/api/v1/key` → budgets and daily requests for free models | USD / requests |
| GitHub Copilot | `/copilot_internal/user` → chat and completions credits | credits |
| Z.ai GLM | `/api/monitor/usage/quota/limit` → only with a Coding Plan | percentages |
| Local usage | `~/.hermes/state.db`, read-only → analytics and models | no card |

Only the services you have are shown: a provider is queried while it has a credential
and is enabled, and a provider whose API answers "no plan / no subscription" is hidden
instead of showing an empty card. The gear icon in the pane lists every provider, what
was detected (`connected`, `no key (VAR)`, the provider's own error) and lets you
uncheck the ones you do not own — unchecked providers are never queried. The selection
is stored per profile in `~/.hermes/quota-live-prefs.json`.

NVIDIA does not expose a quota API; no provider gets invented windows.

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
tests/                   # 32 tests, no secrets and no live HTTP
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

Credentials are resolved only through Hermes' secret resolver (`agent.secret_scope`) for
the variables declared in `plugin.yaml` (`optional_env`) and sent solely to each provider's
official host. No credential-store file, `.env` file, or other tool's login is read.
Values are never printed or persisted, and the panel has no telemetry of its own.

## Tests

```sh
./scripts/verify.sh
```

## License

MIT. See [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md) for attribution of the original UI.
