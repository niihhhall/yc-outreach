# Cloudflare AI Gateway (Phase 2 LLM)

Phase 1 calls Fireworks directly: `LLM_BASE_URL` (Fireworks) + `FIREWORKS_API_KEY`.
Phase 2 calls the gateway Unified API (`/compat`) with `CF_AIG_TOKEN`. The Fireworks key is stored in the gateway (BYOK) and the app never sends it. Each role (`brain-fast`, `brain-cheap`, `brain-vision`, `brain-writer`) goes to its own dynamic route, `dynamic/<role>`, so model choice, fallback and budget live in the route.

Steps marked "Operator, dashboard" are done by hand in the Cloudflare dashboard. The app does not create or change anything in Cloudflare.

## What the app sends (gateway mode)

- `POST $LLM_BASE_URL/chat/completions` with `model: dynamic/<role>` (from `settings.yaml` `ai_gateway.routes`).
- `cf-aig-authorization: Bearer $CF_AIG_TOKEN`. No `Authorization` header, so the gateway uses the stored Fireworks key.
- `cf-aig-collect-log-payload: false` on every request: prompts and completions hold founder data and are never stored in gateway logs. Metadata (tokens, cost, model, status) is still logged.
- `cf-aig-metadata` with `role`, `stage`, `workflow_id` only. No record ids, names, emails or prompt text.
- `cf-aig-custom-cost` when `ai_gateway.custom_cost` is set (see Budget).
- Retries, timeout, JSON mode and the parse-fail retry stay in the app (`settings.yaml` `llm`). The client-side `llm.fallback_model` is not used in gateway mode; each route has its own fallback node.

The app fails fast with a `ConfigError` (variable names only, never values) when `providers.llm: ai_gateway` is set and `CF_AIG_TOKEN` is missing, `LLM_BASE_URL` is not https, or `LLM_BASE_URL` is not the `/compat` URL.

## Setup

1. Operator, dashboard: create a gateway (Compute & AI > AI Gateway > Create), for example `outreach`. Note the account id and the gateway id.
2. Operator, dashboard: turn on Authenticated Gateway in the gateway settings and create an authentication token with Run permission. This is `CF_AIG_TOKEN`. BYOK and dynamic routes require an authenticated gateway.
3. Operator, dashboard: logging and cache.
   - Payload logging OFF. The app already sends `cf-aig-collect-log-payload: false`; if the dashboard shows a payload option, turn it off too. Keep Logs on for metadata (tokens, cost) or turn Logs off entirely.
   - Keep Cache Responses off (responses must never be shared across founders).
   - Keep gateway request retries off (the app retries).
4. Operator, dashboard: add Fireworks as a custom provider (Fireworks is not a native AI Gateway provider): Compute & AI > AI Gateway > Custom Providers > Add Custom Provider, slug `fireworks`, base URL `https://api.fireworks.ai/inference/v1`. The live smoke test (step 9) confirms the base URL; if the route returns 404, try `https://api.fireworks.ai/inference`.
5. Operator, dashboard: Provider Keys > Add API Key, pick the `fireworks` custom provider, paste the Fireworks key, alias `default`. If custom providers are not offered there, stop and report: do not put the Fireworks key in `.env` for Phase 2.
6. Operator, dashboard: create 4 dynamic routes named `brain-fast`, `brain-cheap`, `brain-vision`, `brain-writer`. Each: Start > (optional Budget Limit) > Model node (provider `custom-fireworks`, model = that role's value under `models` in `config/settings.yaml`) with a fallback Model node (`llm.fallback_model`) > End. Deploy each route. `brain-vision` must use an image-capable model.
7. Operator, dashboard: budget and rate limit (see Budget below).
8. App config.
   - `.env`: `LLM_BASE_URL=https://gateway.ai.cloudflare.com/v1/<account_id>/<gateway_id>/compat`, `CF_AIG_TOKEN=<token>`, `FIREWORKS_API_KEY=` (empty).
   - `config/settings.yaml`: `providers.llm: ai_gateway`. `ai_gateway.routes` must match the route names from step 6. Optionally set `ai_gateway.custom_cost`.
9. Check: `uv run outreach check-config`, then `uv run pytest -m live tests/live/test_live.py -k gateway`. In the gateway logs each request shows metadata `role`, `stage`, `workflow_id` and no payload.

Roll back: set `providers.llm: fireworks`, restore `LLM_BASE_URL=https://api.fireworks.ai/inference/v1` and `FIREWORKS_API_KEY`.

## Budget

There is no local LLM spend or token cap. `settings.yaml` `limits` has no LLM entry, and the gateway enforces budgets before the provider is called, so a second local counter would drift from the real cost. The budget lives in the gateway dashboard:

- Operator, dashboard: one gateway spend limit (daily, USD). Starting value for 20 founders/day: USD 2 per day. A blocked request returns 429; the app retries, then raises a retryable `VendorError`.
- Operator, dashboard: a gateway rate limit as a hard request-count backstop. Starting value: 300 requests per hour (sliding).
- Optional: a Budget Limit node per route, or a spend limit split by metadata `role`.
- Spend limits only count models with known pricing. Fireworks arrives as a custom provider, so set `ai_gateway.custom_cost` to Fireworks' per-token prices (USD per token, for example `{per_token_in: 1.0e-07, per_token_out: 2.0e-07}`); the app then sends `cf-aig-custom-cost` on every request.

## Not confirmed in the docs

- That BYOK Provider Keys lists custom providers (step 5).
- The exact custom provider base URL used by the Unified API for Fireworks (step 4).
- That spend limits price a custom provider model without `cf-aig-custom-cost`.
- A gateway-wide payload toggle in the dashboard (the per-request header is enough on its own).

## Sources

- Unified API: https://developers.cloudflare.com/ai-gateway/usage/chat-completion/
- Authenticated gateway: https://developers.cloudflare.com/ai-gateway/configuration/authentication/
- BYOK: https://developers.cloudflare.com/ai-gateway/configuration/bring-your-own-keys/
- Custom providers: https://developers.cloudflare.com/ai-gateway/configuration/custom-providers/
- Fireworks on gateways: https://docs.fireworks.ai/nexus/llm-gateways
- Dynamic routing: https://developers.cloudflare.com/ai-gateway/features/dynamic-routing/usage/
- Custom metadata: https://developers.cloudflare.com/ai-gateway/observability/custom-metadata/
- Logging: https://developers.cloudflare.com/ai-gateway/observability/logging/
- Caching: https://developers.cloudflare.com/ai-gateway/features/caching/
- Spend limits: https://developers.cloudflare.com/ai-gateway/features/spend-limits/
- Custom costs: https://developers.cloudflare.com/ai-gateway/configuration/custom-costs/
- Rate limiting: https://developers.cloudflare.com/ai-gateway/features/rate-limiting/
