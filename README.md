# yc-outreach

Agent pipeline: YC company URLs → founders, verified emails, briefs, and outreach drafts. One operator approves every send.

## Quick start (Phase 1)
1. Copy the env file and fill the Phase 1 keys (`FIREWORKS_API_KEY`, `AIRTABLE_TOKEN`, `AIRTABLE_BASE_ID`, …):
   - Windows: `Copy-Item .env.example .env`
   - macOS/Linux: `cp .env.example .env`
2. `uv sync`
3. Create the Airtable tables from `.kiro/specs/yc-outreach/design.md` (Data section).
4. Fill `config/guardrails.yaml` → `email.warmed_domains` and `compliance.postal_address` (sends are blocked until you do), then `uv run outreach check-config`.
5. Put YC company URLs in `urls.txt`, one per line (git-ignored).
6. `uv run outreach run --input urls.txt --draft` (or paste YC URLs into Airtable `companies.yc_url` and run `uv run outreach run --draft`), then review drafts in Airtable and set `approved`.
7. `uv run outreach send --approved`
8. Someone unsubscribes or says no: `uv run outreach suppress --email <addr> --reason unsubscribe`.

Stages one at a time: `intake`, `research`, `emails`, `brief`, `draft --company-id ID`, `gate --company-id ID`. Then `status`, `notify` (approval summary), `send --approved [--dry-run]`, `sync-replies` (replies, bounces, opt-outs) and `report` (results by company, role and copy source). `outreach run [--input urls.txt] [--draft]` does every stage in one go, including YC URLs you paste into the Airtable `companies.yc_url` column (the row is filled in place). It never sends.

## Phase 2 (Temporal)
`founder_sequence` per company (pipeline stages, operator approval, one founder a day, reply signals) started daily by `daily_batch` at 19:00 Asia/Kolkata. Setup, env vars and signals: `docs/temporal.md`.
```
uv run outreach worker --queue pipeline   # needs TEMPORAL_ADDRESS, TEMPORAL_NAMESPACE, TEMPORAL_API_KEY
uv run outreach schedule apply            # create or update the daily-batch Schedule
```

## Develop
```
uv sync
uv run pre-commit install          # gitleaks + ruff on every commit
uv run ruff check . && uv run ruff format --check .
uv run mypy src scripts
uv run pytest -m "not live"        # unit tests, no network (temporal tests download the test server once)
uv run pytest -m temporal          # workflow tests on the Temporal time-skipping server
uv run pytest -m live              # real vendors; needs .env and a scratch Airtable base
```

PR bot reviews (Greptile, Alex) are posted to the linked Linear issues by `.github/workflows/review-to-linear.yml`. Re-sync one PR by hand: `gh workflow run review-to-linear.yml -f pr_number=<n>`.

## Layout
`src/outreach/{domain,adapters,services,actions,workflows,workers,plugins/social,web}` · config in `config/` · agent context in `.kiro/` and `CONTEXT.md`.

## Swap a vendor
Implement the adapter Protocol in `services/`, then set it in `config/settings.yaml`.
LLM through Cloudflare AI Gateway (Phase 2): see `docs/ai-gateway.md`.

## Social plugin
Off by default (`SOCIAL_ENABLED=false`). LinkedIn and X terms restrict automation; use at your own risk.

License: MIT.
