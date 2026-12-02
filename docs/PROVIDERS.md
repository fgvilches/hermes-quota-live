# Proveedores

## adapters directos

| Proveedor | Endpoint | Auth | Ventanas |
|---|---|---|---|
| DeepSeek | `GET https://api.deepseek.com/user/balance` | `Bearer <DEEPSEEK_API_KEY>` | saldo por moneda (USD/CNY), sin porcentaje |
| OpenCode Go | `GET https://opencode.ai/zen/go/v1/usage` y `GET https://opencode.ai/console/api/go/status` | `Bearer <OPENCODE_GO_API_KEY>` + `x-org-id` | 5 h / 7 d / 30 d en USD |
| OpenRouter | `GET https://openrouter.ai/api/v1/key` | `Bearer <OPENROUTER_API_KEY>` | budgets USD y requests diarios free |
| GitHub Copilot | `GET https://api.github.com/copilot_internal/user` | `token <GH_TOKEN>` (o `GITHUB_TOKEN`) | chat / completions en créditos |
| Z.ai GLM | `GET https://open.bigmodel.cn/api/monitor/usage/quota/limit` | clave raw | `limits[]` del Coding Plan |
| Codex (ChatGPT) | fetcher propio de Hermes (backend de ChatGPT) | login de ChatGPT de Hermes, solo lectura | 5 h / semana (%) |

Notas:

- **DeepSeek no tiene API de plan ni de ventana**: `/user/balance` devuelve
  `total_balance`, `granted_balance` y `topped_up_balance` por moneda. La tarjeta
  muestra el saldo con `unit: USD`/`CNY` y `remaining`, sin `limit` ni `remainingPct`.
  Nunca se suman monedas distintas. Si `is_available` es `false`, la tarjeta queda
  inactiva.
- El workspace id de OpenCode Go se toma de la variable opcional `OPENCODE_WORKSPACE_ID`; si falta, se usan los porcentajes de `/zen/go/v1/usage` y no los montos USD del endpoint de console.
- **Codex (ChatGPT)**: no hay endpoint público estable, así que el adapter delega en el fetcher propio de
  Hermes (`agent.account_usage.fetch_account_usage("openai-codex")`), el mismo que imprime `hermes usage`.
  El login se resuelve con `resolve_codex_runtime_credentials(read_only=True)` — sin refresh ni escritura,
  y el plugin nunca abre un archivo de auth. Una ventana sin `used_percent` no se pinta; sin login la
  tarjeta queda inactiva.
- Si la clave de Z.ai es PAYG, el adapter devuelve `error: no coding plan on the saved key` y **ninguna ventana**; el panel oculta esa tarjeta.
- Un token de GitHub sin Copilot devuelve `error: no Copilot quota on the token's account (...)`; también se oculta.
- OpenRouter con clave sin presupuesto y sin free tier no tiene cuota que mostrar: tarjeta inactiva, oculta.
- NVIDIA devolvió 404 en `/v1/usage`; no hay API de cuota con `NVIDIA_API_KEY`.
- Un User-Agent explícito evita el 403 intermitente de `opencode.ai`.

## selección de servicios

Los adapters corren solo para los proveedores con credencial **y** habilitados. La
selección vive en `~/.hermes/quota-live-prefs.json` (por perfil):

```json
{"hidden": ["zai"], "shown": ["copilot"]}
```

- `hidden`: el adapter ni se ejecuta y la tarjeta no aparece.
- `shown`: la tarjeta se mantiene aunque el proveedor haya contestado "sin plan";
  se muestra el error real del proveedor.
- Sin archivo o con JSON inválido: detección automática (credencial + respuesta apta).

Los ids válidos son `deepseek`, `opencode-go`, `openrouter`, `copilot` y `zai`;
cualquier otro valor se descarta al guardar. `GET /providers` lista cada proveedor
con `hasCredential`, `enabled`, `active`, `detail` y los nombres de variable (`env`,
nunca valores); `POST /prefs` guarda `hidden`/`shown`.

## fallback

Si no hay adapters directos, se consulta el servidor local de `opencode-quota-gui`
en `127.0.0.1:4144` (cuando existe) y siempre se leen tokens/proyectos/modelos de
`~/.hermes/state.db` en modo solo lectura.

`source` del snapshot: `opencode` (fuente original completa), `mixed` (directa + local)
o `hermes` (sólo datos locales).
