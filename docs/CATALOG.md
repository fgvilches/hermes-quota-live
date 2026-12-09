# Publicar en el catálogo de Hermes

Convención oficial (resumen de la guía *Submitting to the Plugin Catalog*):

1. Repo **público** y clonable por HTTPS.
2. `plugin.yaml` + al menos un entrypoint: `__init__.py`, `desktop/plugin.js` y/o
   `dashboard/manifest.json`. Este repo trae los tres.
3. Validar exactamente el commit que se va a fijar:

   ```sh
   hermes plugins validate . --install-deps
   ```

4. PR a `NousResearch/hermes-agent` agregando **un** archivo
   `plugin-catalog/<name>.yaml` con `repo`, `sha` de 40 caracteres, `version`
   entre comillas, `category: desktop`, `maintainer` y `capabilities`.
5. El CI clona el SHA fijado y corre el validador; un maintainer revisa y mergea.
6. Actualizar = nuevo PR que cambia el SHA (nunca self-updating code).

Reglas que ya respeta este plugin: secretos vía Hermes, sin parcheos de core,
sin `eval`/`new Function` ni imports fuera del SDK en `desktop/plugin.js`,
superficies públicas únicamente, sin telemetría propia.

Pendiente para una submission prolija: bilingüe en la UI, screenshots fijados al SHA del
release y `description` de catálogo con los providers que se consultan. (Resuelto en 0.2.0:
UI en inglés, screenshots y description pinneados al SHA.)

## Estado actual

El repo público es https://github.com/fgvilches/hermes-quota-live. Entry del catálogo en
`docs/catalog-entry.yaml`, fijado al commit `e6783b4c8d1080809043c7f5802c6ab81767968c` (versión 0.3.0: Anthropic, Claude
DirectSDK, Gemini y Antigravity sobre la base 0.2.0 con DeepSeek y la selección de servicios).

- 0.1.0: PR https://github.com/NousResearch/hermes-agent/pull/159051 (mergeado).
- 0.2.0: PR de bump de SHA en `NousResearch/hermes-agent` (`plugin-catalog/hermes-quota-live.yaml`).

Regla 11 resuelta: el backend declara `optional_env` en `plugin.yaml` y resuelve las
credenciales únicamente con `agent.secret_scope.get_secret()`. No lee `auth.json`, `.env`
ni el login de otras CLI. Lo único que escribe es `~/.hermes/quota-live-prefs.json`
(la selección de servicios del panel), dentro del home del perfil activo.

Referencias:
- https://hermes-agent.nousresearch.com/docs/developer-guide/plugins/catalog-submission
- https://hermes-agent.nousresearch.com/docs/developer-guide/desktop-plugin-sdk
