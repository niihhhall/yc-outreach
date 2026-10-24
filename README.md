<div align="center">

# yc-outreach

**Personal, fact-checked founder outreach. Built by agents, approved by a human.**

Paste a list of YC companies. Get every founder, a verified email with its source,
a five-line brief, and drafts for email, LinkedIn and X that only say things that are true.
Nothing is ever sent until you say yes.

[![CI](https://github.com/niihhhall/yc-outreach/actions/workflows/ci.yml/badge.svg)](https://github.com/niihhhall/yc-outreach/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![uv](https://img.shields.io/badge/packaging-uv-DE5FE9)
![Temporal](https://img.shields.io/badge/orchestration-Temporal-000000?logo=temporal&logoColor=white)
![mypy](https://img.shields.io/badge/types-mypy%20strict-2A6DB2)
![Ruff](https://img.shields.io/badge/lint-ruff-D7FF64?logo=ruff&logoColor=black)
![License](https://img.shields.io/badge/license-MIT-green)

[How it works](#how-it-works) · [Quick start](#quick-start) · [Guardrails](#guardrails) · [Architecture](#architecture) · [Phase 2](#phase-2-running-it-every-day) · [Contributing](#contributing)

</div>

---

## Why

Cold outreach to founders usually fails in one of two ways: it is generic, or it is wrong.
`yc-outreach` is built around the opposite rules:

- **Every claim has a source.** Briefs and drafts may only use facts the pipeline fetched, each with a URL.
- **Every email has a provenance.** Published, pattern-matched, finder or guess, plus a confidence level. Low confidence is never sent.
- **A human approves every send.** The system drafts, checks and queues. It never decides to contact someone.
- **No means no, forever.** An unsubscribe or "not interested" stops contact on every channel, permanently.

## How it works

```mermaid
flowchart LR
    A[YC URLs or a screenshot] --> B[intake]
    B --> C[research]
    C --> D[email find]
    D --> E[verify]
    E --> F[brief + plan]
    F --> G[draft]
    G --> H{gate}
    H -- pass --> I[(Airtable review queue)]
    H -- fail --> J[rewrite once] --> H
    I --> K((Operator approves))
    K --> L[send]
    L --> M[sync replies]
    M -- unsubscribe / not interested --> N[suppress forever]
```

| Stage | What it does |
|---|---|
| **intake** | Normalizes YC URLs (or reads a screenshot with a vision model), dedupes, creates one company record each. |
| **research** | Reads the YC page and company site: active founders, titles, public LinkedIn and X links, up to 8 sourced facts. |
| **email find** | Waterfall: published address, a pattern proven by a real address on the domain, finder APIs, then a research agent. Never invents. |
| **verify** | Reoon, then MillionVerifier on unknowns. Catch-all domains are never "confirmed" unless the address was published. |
| **brief + plan** | One-sentence summary, five-line brief (ICP, GTM motion, stage, signal, hook) and the pitch order across founders. |
| **draft** | Email, LinkedIn note, LinkedIn DM and X DM per founder, opening with a real fact about their company. |
| **gate** | Rule checks: a company fact, exactly one call to action, length caps, no placeholders, no invented numbers. One rewrite, then a human. |
| **send** | Approved emails only, through every guardrail, with a durable claim so an email is never sent twice. |
| **sync replies** | Reads the inbox, classifies replies, applies opt-outs on every channel, records real bounces only. |

Each stage is idempotent: re-running skips finished work (`record_id:stage`) and never spends API credits twice.

## Quick start

**Requirements:** Python 3.12, [uv](https://docs.astral.sh/uv/), an Airtable base, and API keys for the providers you enable.

```bash
git clone https://github.com/niihhhall/yc-outreach.git
cd yc-outreach
uv sync
cp .env.example .env                 # Windows: Copy-Item .env.example .env
uv run outreach check-config         # validates config/*.yaml and tells you what is missing
```

1. **Create the Airtable tables** listed in [`.kiro/specs/yc-outreach/design.md`](.kiro/specs/yc-outreach/design.md) (Data section). Field names are exact.
2. **Fill the keys** you need in `.env`. Every key is optional until the stage that uses it runs.
3. **Set your sender** in `config/guardrails.yaml`: `email.warmed_domains` and `compliance.postal_address`. Sends stay blocked until both are set.
4. **Run the pipeline**, which never sends:

```bash
uv run outreach run --input urls.txt            # intake, research, emails, brief
uv run outreach run --input urls.txt --draft    # ... plus drafts and the gate
```

You can also paste YC links straight into the Airtable `companies.yc_url` column and run `uv run outreach run`. The row is filled in place.

5. **Review and approve** drafts in Airtable (tick `approved`), then send:

```bash
uv run outreach sync-replies          # always first, so new opt-outs apply
uv run outreach send --approved --dry-run
uv run outreach send --approved
```

### Command reference

| Command | Purpose |
|---|---|
| `outreach run [--input FILE] [--draft]` | Every stage in order. Never sends. |
| `outreach intake` · `research` · `emails` · `brief` | Run one stage. |
| `outreach draft --company-id ID` · `gate --company-id ID` | Draft and check one company. |
| `outreach status` | Progress per company, no founder names or emails printed. |
| `outreach notify` | Approval summary to Slack, or the terminal. |
| `outreach send --approved [--dry-run]` | Send approved emails that pass every guardrail. |
| `outreach sync-replies` | Replies, bounces and opt-outs from the inbox. |
| `outreach report` | Sent, replies, bounces and opt-outs by company, role and copy source. |
| `outreach suppress --email ADDR --reason unsubscribe` | Stop all contact with a person forever. |
| `outreach worker --queue pipeline` · `schedule apply` | Phase 2 Temporal worker and daily schedule. |
| `outreach web [--port N]` | Phase 2 webhooks and read-only dashboard ([docs](docs/web.md)). |
| `outreach check-config` | Validate configuration and list warnings. |
| `outreach sandbox status` | Sandbox ON/OFF, the target inbox and the ledger counts ([docs](docs/sandbox.md)). |
| `outreach sandbox cleanup [--dry-run]` | Delete what the sandbox created, restore what it changed. |

### Sandbox mode

Set `SANDBOX_EMAIL` (local `.env` only) to run the full flow, CLI, Temporal worker and web
service, without emailing a real person: every email goes to that one inbox with a
`[SANDBOX]` subject, every Airtable write is ledgered, and `outreach sandbox cleanup` undoes it.
All other guardrails still apply. The base is shared with production, so pause the production
`daily-batch` Schedule and suspend the Render worker for the whole test (step 0 of the
runbook). Runbook: [docs/sandbox.md](docs/sandbox.md).

## Guardrails

The rules live in [`config/guardrails.yaml`](config/guardrails.yaml) and are enforced in code, with tests. They are not suggestions.

| Rule | Enforcement |
|---|---|
| No send without `approved = true` | Checked on every send, after a fresh read of the draft. |
| Max 20 emails per sending domain per day | Counted in the operator's timezone, safe across midnight. |
| One founder per company per day | Later emails may name earlier contacts only if they were really emailed. |
| Warmed custom domain only | SPF and DMARC (and DKIM when configured) are checked; shared inbox domains are refused. |
| Fresh address check before sending | A missing verifier key blocks real sends instead of skipping the check. |
| Never email twice | A durable claim is written before the mailer is called; unresolved sends need a human. |
| Opt-outs are permanent | Stored as hashed email, LinkedIn and X identities, kept even if the founder record is deleted. |
| Spoof-resistant bounces | Only real delivery notices that cite a message we sent can mark an address invalid. |
| CAN-SPAM footer | Every email carries an unsubscribe line, a postal address and a `List-Unsubscribe` header. |
| No dashes in generated text | Em and en dashes are cleaned and then rejected, in drafts, docs and code. |

## Architecture

```text
src/outreach/
  domain/      pure models and rules: stages, gate, replies, pitch order, text
  adapters/    Protocols: LLM, Store, Researcher, EmailFinder, Verifier, Mailer, Notifier
  services/    vendor clients behind those Protocols (Airtable, Fireworks, Tavily, Exa, ...)
  actions/     one module per stage; imports adapters only, never a vendor SDK
  workflows/   Temporal workflows: deterministic, no I/O
  workers/     Temporal activities and worker entrypoint
  web/         FastAPI webhooks (AgentMail, Slack, Context.dev) and the read-only dashboard
  cli.py       the `outreach` command
config/        settings.yaml (providers, models per role), guardrails.yaml, playbook.yaml
```

**Swap any vendor** by implementing its Protocol in `services/` and selecting it in `config/settings.yaml`.
Models are chosen per role (`brain-fast`, `brain-cheap`, `brain-vision`, `brain-writer`), every LLM response is
parsed into a pydantic model, and a parse failure is retried once before going to a human.

| Concern | Default | Alternatives |
|---|---|---|
| LLM | Fireworks (OpenAI-compatible) | Cloudflare AI Gateway with BYOK ([docs](docs/ai-gateway.md)) |
| Research | Tavily | Exa, Bright Data |
| Email finding | Published, pattern, GetProspect | Prospeo, Hunter, Exa agent |
| Verification | Reoon | MillionVerifier |
| Store | Airtable | In-memory (dry runs) |
| Mail | AgentMail | Any `Mailer` implementation |
| Orchestration | CLI | Temporal Cloud ([docs](docs/temporal.md)) |

## Phase 2: running it every day

Phase 2 turns the CLI into a durable daily process on [Temporal](https://temporal.io):

- **`daily_batch`** runs every evening at 19:00 Asia/Kolkata and starts one workflow per company, never twice for the same one.
- **`founder_sequence`** runs the pipeline, waits for the operator's `approve` signal, then contacts one founder per day in pitch order.
- **Reply signals** decide what happens next: unsubscribe or not interested stops everything, "not now" pauses 30 days, interested or a referral stops and alerts you.

```bash
uv run outreach worker --queue pipeline   # needs TEMPORAL_* plus the provider keys (fails fast, names only)
uv run outreach worker --check            # env + Temporal connectivity smoke test, exit 0/1/2
uv run outreach schedule apply            # create or update the daily schedule
uv run outreach web                       # webhooks + dashboard on $PORT (fails fast without its secrets)
```

The pipeline worker runs on Render from the Blueprint `render.yaml`: see [docs/render.md](docs/render.md).
The web service (AgentMail replies and bounces, the Slack Approve button, Context.dev events and a
read-only dashboard) is the second Blueprint service: see [docs/web.md](docs/web.md).

| Status | Item |
|---|---|
| Done | Phase 1 pipeline, CLI, guardrails, reply tracking |
| Done | Cloudflare AI Gateway routes |
| Done | Temporal workflows and schedule |
| Done | Render worker deployment |
| Done | Webhooks and dashboard |
| Done | Jev gate and reply triage, opt-in via `providers.gate` / `providers.replies` (default `rules`, see docs/jev.md) |
| Done | Sandbox mode for end-to-end tests without real sends (docs/sandbox.md) |
| Planned | Careers-page monitors, opt-in social plugin, ramp to 20 founders a day |

## Development

```bash
uv sync
uv run pre-commit install                      # gitleaks + ruff on every commit
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest -m "not live and not temporal"   # unit tests, no network
uv run pytest -m "temporal and not live"       # workflows on the Temporal time-skipping server
uv run pytest -m live                          # real vendors; needs .env and a scratch Airtable base
uv run python scripts/codemap.py               # regenerate .kiro/steering/codemap.md (a unit test fails if stale)
```

Every change ships as a pull request reviewed by two AI reviewers (Greptile and Alex) plus CI.
Their scores are posted to the linked Linear issue automatically by
[`review-to-linear.yml`](.github/workflows/review-to-linear.yml). Each fix comes with a regression test that fails before it.

## Responsible use

This project contacts real people. Please use it the way it was designed:

- Respect each platform's terms. The social plugin is **off by default** (`SOCIAL_ENABLED=false`); LinkedIn and X restrict automation, so use it at your own risk.
- Follow the email laws that apply to you (CAN-SPAM, GDPR, CASL). The footer and opt-out handling help, they do not replace your own judgement.
- Keep personal data only as long as you need it (`data.retention_days`, default 90). Never commit `.env`, founder data or replies; gitleaks runs in pre-commit and CI.

## Contributing

Issues and pull requests are welcome.

1. Read [`CONTEXT.md`](CONTEXT.md) for the vocabulary and [`.kiro/steering/`](.kiro/steering) for the project rules.
2. Write the failing test first, then the fix.
3. Keep actions free of vendor SDKs, keep workflow code deterministic, and never use an em or en dash.
4. Run the full check list above before opening a PR.

## License

[MIT](LICENSE) © 2026 Nihal Mishra
