# yc-outreach

Agent pipeline: YC company URLs → founders, verified emails, briefs, and outreach drafts. One operator approves every send.

## Quick start (Phase 1)
1. `cp .env.example .env` and fill the Phase 1 keys.
2. `uv sync`
3. Put YC company URLs in `urls.txt`, one per line.
4. `uv run outreach run --input urls.txt` → review drafts in Airtable/Slack → set `approved`.
5. `uv run outreach send --approved`

## Layout
`src/outreach/{domain,adapters,services,actions,workflows,workers,plugins/social,web}` · config in `config/` · agent context in `.kiro/` and `CONTEXT.md`.

## Swap a vendor
Implement the adapter Protocol in `services/`, then set it in `config/settings.yaml`.

## Social plugin
Off by default (`SOCIAL_ENABLED=false`). LinkedIn and X terms restrict automation; use at your own risk.

License: MIT.
