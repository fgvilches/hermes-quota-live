# Changelog

## 0.4.1 — 2026-12-11

- **Cubierta del catálogo arreglada**: la captura de la tienda es `docs/screenshots/vista-usado.png`
  (la que muestra el panel real con el chip fijado). La entrada apuntaba a `panel-cuota.png`, que ya
  no existe tras el renombrado; un enlace roto en la tienda no se ve, simplemente no aparece la imagen.
  La captura antigua quedó como `vista-usado2.png` y no se publica: es la UI de 0.3.x, en español y
  con "Cloida" de typo. La cubierta se rehizo con una captura real del panel (no un mockup): Xiaomi MiMo
  suma su tag en la fila de proveedores, con el mismo estilo que los demás.
- Entrada del catálogo al día: Xiaomi MiMo en la lista de proveedores, `token-plan-{cn,sgp}.xiaomimimo.com`
  en el disclosure de red, y una nota de que necesita una clave `tp-` de Token Plan.

## 0.4.0 — 2026-12-11

- **Xiaomi MiMo**: tarjeta del Token Plan (`GET /v1/platform/token_plan` en
  `token-plan-cn` / `token-plan-sgp`) a partir de la clave `tp-` de `XIAOMI_API_KEY`;
  muestra créditos usados/total y el fin del período, y sin plan la tarjeta se oculta
  en vez de inventar una ventana. La región sale de `MIMO_TOKEN_PLAN_REGION` o del
  host de `XIAOMI_BASE_URL`, y si no se puede deducir se prueban las dos. Con 6 tests
  unitarios nuevos del adapter (HTTP simulado, sin secretos).
- **Pick what the status chip shows**: a "Status bar" selector in the Quota tab and a `pin` toggle on
  every percentage window choose which window the `Usage N%` chip reports (e.g. Claude current
  session instead of the highest window). Default stays "Highest usage (auto)"; the choice is kept in
  the renderer's localStorage and falls back to auto while the pinned window is not reporting.
- **verify.sh finds Hermes' python**: it now picks the first interpreter that can import FastAPI
  (`HERMES_PYTHON`, the Hermes venvs, the bundled Desktop payload, the `hermes` launcher's shebang)
  instead of a hard-coded path, and `tests/test_plugin_api.py` skips cleanly under a plain system
  python instead of erroring on `import fastapi`.
- **The status chip toggles the pane**: clicking `Usage N%` opens the panel and clicking it again
  minimizes it. The pane is now registered `hideOnly`, so the host offers Minimize instead of
  Close (closing the only pane of a plugin turned the whole plugin off).
- **Hermes-reported providers in the gear**: providers whose cards come from Hermes' usage cache
  (Codex, Antigravity Subscription DirectSDK, other plugins' DirectSDK logins) are now listed in the
  settings gear and can be unchecked; a hidden slug is neither shown nor queued for refresh, and its
  choice survives a poll where its plugin is not loaded.
- **Round provider initials**: the mark is a fixed 24px circle with inline sizing, so one or two
  letters no longer stretch it into an oval.
- **Refreshed catalog image**: `docs/screenshots/vista-usado.png` (the existing catalog `image`) is
  replaced in place with an updated cover (2560x1280); no new asset or catalog field. Quota tab labels in English
  (`Percentage`, `Used`).

## 0.3.2 — 2026-12-10

- **Todas las cuotas, como la app Conduit**: el panel ahora lee también lo que Hermes ya publica en
  `model.options` (`providers[].usage.windows`, vía `agent.account_usage_cache`). Aparecen solos los
  proveedores que reportan uso — Codex, los DirectSDK de otros plugins, pools y proveedores nativos —
  sin que el plugin conozca cada API. La lectura es solo de caché (cero latencia); si falta o está
  vieja, se pide un refresco en background y la tarjeta aparece en el siguiente refresco del panel.

## 0.3.1 — 2026-12-10

- **Claude DirectSDK en planes Enterprise**: esos planes no tienen ventanas de sesión/semana; Claude
  Code reporta solo un pozo de créditos (`extra_usage`) que el hook del proveedor entrega como línea
  de detalle. El panel ahora la convierte en una ventana real (`Extra usage (USD)`, p. ej. 1.81 / 200),
  así la tarjeta deja de salir vacía.

## 0.3.0 — 2026-12-09

- **Cuatro proveedores nuevos**: **Claude (Anthropic)** por el endpoint OAuth de uso
  (`GET https://api.anthropic.com/api/oauth/usage`) resuelto con la credencial que Hermes ya
  guarda (`agent.account_usage.fetch_account_usage`), con fallback directo si declarás
  `CLAUDE_CODE_OAUTH_TOKEN`; **Claude DirectSDK** por el hook del plugin
  `claude-subscription-directsdk-experimental` (los límites reales que reporta Claude Code);
  **Gemini** por Gemini Code Assist `retrieveUserQuota` con un `GEMINI_OAUTH_REFRESH_TOKEN`
  declarado a Hermes; y **Antigravity** por el hook `fetch_account_usage` del primer plugin de
  Antigravity instalado.
- Cada proveedor nuevo respeta el modelo de 0.2.0: sin credencial no se consulta y aparece en la
  tuerca con su motivo (`no-credentials`, `api-key-has-no-quota-endpoint`,
  `no-antigravity-provider`, `login-expired`, …). Si está habilitado y no puede reportar, la
  tarjeta dice **por qué** en vez de inventar un número.
- Los porcentajes de los hooks de cuenta se usan tal cual (0..100): se elimina la heurística
  `<= 1 → ×100` (issue upstream #145660).
- Los hooks lentos (Claude Code, Antigravity, Anthropic) se memoizan 60 s por slug y el lote
  completo se acota a ~9 s, para que el panel no lance un proceso nuevo cada 30 s.
- Seguridad: el plugin no abre `.env`, `auth.json`, el login de Claude Code, `~/.gemini` ni ningún
  store de credenciales; el refresh de Gemini ocurre en memoria contra el endpoint público de
  Google y el access token se descarta. Lo único que escribe sigue siendo
  `~/.hermes/quota-live-prefs.json` (booleanos, sin secretos).
- Tests: 70 unitarios, sin secretos ni HTTP real.

## 0.2.0 — 2026-11-30

- **DeepSeek**: nueva tarjeta con el saldo real de la cuenta directa
  (`GET https://api.deepseek.com/user/balance`, `DEEPSEEK_API_KEY`). El endpoint no
  expone plan ni ventana: la tarjeta muestra el saldo por moneda (`USD`/`CNY`) sin
  inventar porcentaje, y no suma monedas distintas.
- **Solo los servicios que tenés**: un proveedor se consulta únicamente si hay
  credencial y está habilitado. Si la API responde "sin plan/sin suscripción"
  (Z.ai PAYG, Copilot sin cuota, OpenRouter sin presupuesto ni free tier) la tarjeta
  se oculta en vez de aparecer vacía.
- **Tuerca de ajustes** en el panel: mini modal con la lista de proveedores, el
  estado detectado (`connected`, `no key (VAR)`, error del proveedor) y un check por
  servicio. La selección se guarda por perfil en `~/.hermes/quota-live-prefs.json`;
  los desmarcados ni siquiera se consultan.
- Fuera las tarjetas placeholder "sin fuente de cuota": el uso local es analítica,
  no cuota. El panel queda vacío con una nota clara cuando no hay nada que mostrar.
- El chip de la barra de estado muestra el saldo (p. ej. `$9.35`) cuando el único
  dato disponible es un balance.
- Catalog review fixes: English is now the default UI language across the pane,
  notices and backend notes; all provider keys moved to `optional_env` (`GH_TOKEN`
  included); `state.db` follows the active Hermes profile via
  `hermes_constants.get_hermes_home()`; the missing `dist/index.js` manifest entry
  was dropped.
- Removed the local-only `gh auth token` fallback. Copilot uses `GH_TOKEN`/
  `GITHUB_TOKEN` exclusively through Hermes' secret scope, as required by the
  catalog rules.
- Fix: el backend ya no consulta `opencode-quota-gui` en 4144 en cada refresco. Ese
  servidor exige OpenCode >=2.0.16 y con CLI 1.x nunca entregó cuota real; solo
  llenaba el panel de `URLError [Errno 61]`. Ahora es opt-in con `HERMES_QUOTA_OQG=1`.
- Fix: direct provider adapters now run under the active profile's secret scope.
  Plugin API routes are served outside a conversation turn, so `get_secret()` used
  to see only `os.environ` and every provider card disappeared after reinstalling
  (`Fuente: hermes`, `Sin fuente de cuota`). The backend installs
  `build_profile_secret_scope(hermes_home())` for the credential read and restores
  it afterwards; an existing scope is never replaced.
- Tests: 32 unitarios, sin secretos ni HTTP real (adapters, selección, prefs,
  scope de credenciales).

## 0.1.0

- Panel Quota & Usage para Hermes Desktop con pestañas Cuota / Análisis / Modelos / Info.
- Adapters directos de OpenCode Go, OpenRouter, GitHub Copilot y Z.ai.
- Fallback a opencode-quota-gui y a `~/.hermes/state.db`.
- Selector de porcentaje Usado / Libre y chip `Uso N%`.
- 15 tests unitarios sin secretos ni HTTP real.
