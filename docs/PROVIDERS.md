# Providers

## Direct adapters (secret-gated)

| Provider | Endpoint | Auth | Windows |
|---|---|---|---|
| DeepSeek | `GET https://api.deepseek.com/user/balance` | `Bearer <DEEPSEEK_API_KEY>` | balance per currency (USD/CNY), no percentage |
| Xiaomi MiMo | `GET https://token-plan-{cn\|sgp}.xiaomimimo.com/v1/platform/token_plan` | `Bearer <XIAOMI_API_KEY>` (`tp-` Token Plan key) | Token Plan credits + period end |
| OpenCode Go | `GET https://opencode.ai/zen/go/v1/usage` and `GET https://opencode.ai/console/api/go/status` | `Bearer <OPENCODE_GO_API_KEY>` + `x-org-id` | 5 h / 7 d / 30 d in USD |
| OpenRouter | `GET https://openrouter.ai/api/v1/key` | `Bearer <OPENROUTER_API_KEY>` | budgets in USD and free-model daily requests |
| GitHub Copilot | `GET https://api.github.com/copilot_internal/user` | `token <GH_TOKEN>` (or `GITHUB_TOKEN`) | chat / completions in credits |
| Z.ai GLM | `GET https://open.bigmodel.cn/api/monitor/usage/quota/limit` | raw key | Coding Plan `limits[]` |

Notes:

- **DeepSeek has no plan or window API**: `/user/balance` returns
  `total_balance`, `granted_balance` and `topped_up_balance` per currency. The card
  shows the balance with `unit: USD`/`CNY` and `remaining`, with no `limit` and no
  `remainingPct`. Different currencies are never added together. If `is_available`
  is `false`, the card is inactive.
- The OpenCode Go workspace id comes from the optional `OPENCODE_WORKSPACE_ID`
  variable; without it the card uses the percentages of `/zen/go/v1/usage` instead
  of the USD amounts from the console endpoint.
- **Xiaomi MiMo**: `/v1/platform/token_plan` requires the `tp-` Token Plan key,
  not the inference key. The region comes from `MIMO_TOKEN_PLAN_REGION`
  (`cn`/`sgp`) or, if unset, from the host present in `XIAOMI_BASE_URL`; if it
  cannot be inferred, both regions are tried. The answer carries credits, not a
  cash balance: the card shows `used`/`limit` in `credits` and the period end as
  `resetAt`. Without a plan it returns `error: no Token Plan credits on the saved
  key` and the panel hides that card.
- A PAYG Z.ai key returns `error: no coding plan on the saved key` and **no
  windows**; the panel hides that card.
- A GitHub token without Copilot returns `error: no Copilot quota on the token's
  account (...)`; it is hidden too.
- An OpenRouter key with no budget and no free tier has no quota to show: the card
  is inactive and hidden.
- NVIDIA answered 404 on `/v1/usage`; there is no quota API for `NVIDIA_API_KEY`.
- An explicit User-Agent avoids `opencode.ai`'s intermittent 403.

## Subscription providers (hook-based, no own secret)

Four providers do not authenticate with a plugin-declared secret. They run through
Hermes' own published account-usage surfaces — in-process whenever the plugin host
has them, and otherwise they degrade to an explicit reason card. They are always
probed (unless disabled in the settings) because their credential is Hermes' own
login.

| Provider | How quota is read | Windows |
|---|---|---|
| Claude (Anthropic) | `fetch_account_usage('anthropic')` (Hermes' OAuth fetcher, including its 401 pool-refresh retry); if the hook is unavailable, a direct `GET https://api.anthropic.com/api/oauth/usage` with the **declared** `CLAUDE_CODE_OAUTH_TOKEN`/`ANTHROPIC_TOKEN` (headers `Bearer` + `anthropic-beta: oauth-2025-04-20` + `User-Agent: claude-code/2.1.0`) | `limits[]` preferred (percent 0..100), else `five_hour`/`seven_day`/`seven_day_opus`/`seven_day_sonnet` (`utilization`, **never** scaled — issue #145660), plus `extra_usage` |
| Claude DirectSDK | `fetch_account_usage('claude-subscription-directsdk-experimental')` → Claude Code's own `get_usage` control request (needs the `claude` binary and the provider plugin registered) | the snapshot's windows, `used_percent` copied straight through |
| Gemini | declared `GEMINI_OAUTH_REFRESH_TOKEN` only (never a file): refresh at `POST https://oauth2.googleapis.com/token` with Gemini CLI's public installed-app client, then `POST .../v1internal:loadCodeAssist` and `POST .../v1internal:retrieveUserQuota {project}` | one window per `buckets[].modelId` (`remainingFraction` 0..1 → `used = 100 - frac*100`) |
| Antigravity | the first registered slug of `antigravity-subscription-directsdk`, `antigravity-oauth`, `antigravity` → `fetch_account_usage(slug)` (the provider plugin spawns `agy -p /usage` itself) | the snapshot's windows |

Percent semantics: every one of these sources already reports 0..100, so the values
are copied straight through. The `<= 1 → ×100` heuristic of older helpers is
deliberately absent — it misreads a fresh 1 % window as 100 % (Hermes issue #145660).

### Reason cards

When a hook cannot produce numbers, the card is `active: false` with a stable
reason code in **both** `error` and `windows[0].status`, so the settings dialog can
explain the state:

| Reason | Meaning |
|---|---|
| `no-credentials` | nothing declared and Hermes' own resolver has no credential either |
| `api-key-has-no-quota-endpoint` | only an API key exists (`ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`); no OAuth quota endpoint accepts it |
| `login-expired` | the endpoint answered 401/403 for the OAuth login |
| `token-refresh-failed` | the Gemini refresh grant failed |
| `free-tier-retired` / `consumer-tier-deprecated` | Google retired Code Assist quota for this client/tier |
| `no-claude-binary` / `no-provider` | Claude Code (or its provider plugin) is not installed/registered |
| `no-antigravity-provider` | no Antigravity provider plugin registered |
| `no-quota-source` | the hook ran but returned nothing usable |
| `timeout` | the whole collect batch exceeded its ~9 s budget; a slow hook lands in the 60 s memo on the next refresh |

`provider_status()` (the `/providers` route) answers the same codes as `reason` for
the dialog, with local checks only — declared secrets, Hermes' credential pool
(`agent.credential_pool`, a published surface), `shutil.which('claude')`, and
the provider registry. Nothing in it touches the network.

## Hermes-reported providers (generic source)

`collect_hermes_usage_cards()` adds every provider Hermes itself already
reports usage for — the same payload the Conduit app reads from
`model.options` (`providers[].usage.windows`). It iterates `list_providers()`
and, for each profile with usage support (`has_account_usage`), reads
`agent.account_usage_cache`:

- **Fresh snapshot** → one card per provider: `used_percent` (0..100) copied
  straight through, `limit: 100`, `resetAt`, and `status` = the window's
  detail or its non-`account` scope. A snapshot with no windows but a
  credit-pot detail line (Claude enterprise plans) becomes an `extra_usage`
  amount window through `_extra_usage_windows`.
- **Missing or stale snapshot** → no card and no inline probe: the slug is
  queued for **one** background `refresh_account_usage_async` call
  (fire-and-forget), so this source adds no latency to a panel poll; the
  reading appears on a later refresh once Hermes has fetched it.
- Providers without a usage fetcher are skipped entirely, and any import or
  runtime failure yields an empty list — the snapshot never depends on this
  source.

The source runs **outside** the secret executor (it needs no credentials) and
is merged with a de-dupe on `provider`: the specific adapters above win, so
Claude DirectSDK's `extra_usage` handling and every reason card stay intact,
and the generic source contributes the providers no adapter knows — Codex,
other plugins' directsdk logins, native subscription providers.

`enabled` still rules the providers the gear lists: a provider unchecked in
the settings is never resurrected from the cache. A slug the gear cannot list
cannot be unchecked anywhere, so it is shown whenever Hermes has a fresh
reading; no new ids are added to `PROVIDERS` and the settings dialog stays
the same.

## Service selection

Adapters and hooks run only for providers that are **enabled**. The selection lives
in `~/.hermes/quota-live-prefs.json` (per profile):

```json
{"hidden": ["zai"], "shown": ["copilot"]}
```

- `hidden`: the adapter is never executed and the card never appears.
- `shown`: the card is kept even when the provider answered "no plan"; the
  provider's real error is shown.
- No file or invalid JSON: automatic detection (credential + a usable answer).

Valid ids are `deepseek`, `xiaomi`, `opencode-go`, `openrouter`, `copilot`,
`zai`, `anthropic`, `claude-subscription-directsdk-experimental`, `gemini` and
`antigravity`; anything else is dropped when saving. `GET /providers` lists every
provider with `hasCredential`, `enabled`, `active`, `detail` and, for the hook
providers, the stable `reason`; `POST /prefs` saves `hidden`/`shown`.

Hook results are memoised per slug for 60 s so a refresh does not spawn the
Claude/Antigravity CLIs again on every poll; the whole collect pass is bounded to
~9 s and a slow hook is answered with a `timeout` reason card.

## Fallback

If no direct adapter answers, the local `opencode-quota-gui` server on
`127.0.0.1:4144` is consulted (when it exists, opt-in) and tokens/projects/models
are always read from `~/.hermes/state.db` in read-only mode.

The snapshot's `source` is: `opencode` (the original source, complete), `mixed`
(direct + local) or `hermes` (local data only).
