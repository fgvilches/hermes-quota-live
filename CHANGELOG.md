# Changelog

## Unreleased

- **Claude Subscription**: tarjeta con las ventanas reales de la abonación
  (`GET https://api.anthropic.com/api/oauth/usage`): sesión de 5 h y semana, con
  `utilization` como porcentaje usado, `resets_at` como `resetAt` y la `severity`
  de `limits` como `status`. El token no es una variable `.env`: se resuelve con el
  API propio de Hermes (`agent.anthropic_credentials.resolve_anthropic_token`, el
  mismo que usa `hermes usage`), de modo que el plugin nunca abre un archivo de
  credenciales. Sin ventanas la tarjeta se oculta en vez de inventar un porcentaje.
- Tests: 4 unitarios nuevos del adapter de Claude (HTTP simulado, sin secretos).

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
