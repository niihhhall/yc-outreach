<div align="center">

# yc-outreach

**Personal, fact-checked founder outreach. Built by agents, approved by a human.**

Give it a list of YC companies. Get every founder, a verified email with its source,
a five-line brief, and drafts for email, LinkedIn and X that only say things that are true.
Nothing is ever sent until you say yes.

[![CI](https://github.com/niihhhall/yc-outreach/actions/workflows/ci.yml/badge.svg)](https://github.com/niihhhall/yc-outreach/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![uv](https://img.shields.io/badge/packaging-uv-DE5FE9)
![Temporal](https://img.shields.io/badge/orchestration-Temporal-000000?logo=temporal&logoColor=white)
![mypy](https://img.shields.io/badge/types-mypy%20strict-2A6DB2)
![Ruff](https://img.shields.io/badge/lint-ruff-D7FF64?logo=ruff&logoColor=black)
![License](https://img.shields.io/badge/license-MIT-green)

</div>

---

## Table of contents

1. [About the project](#about-the-project)
2. [Features](#features)
3. [How it works](#how-it-works)
4. [Built with](#built-with)
5. [How to install and run](#how-to-install-and-run)
6. [How to use](#how-to-use)
7. [Running every day (Phase 2)](#running-every-day-phase-2)
8. [Guardrails](#guardrails)
9. [Project structure](#project-structure)
10. [Tests](#tests)
11. [Status and roadmap](#status-and-roadmap)
12. [How to contribute](#how-to-contribute)
13. [Responsible use](#responsible-use)
14. [Credits](#credits)
15. [License](#license)

## About the project

### Motivation

Cold outreach to founders usually fails in one of two ways: it is generic, or it is wrong.
A founder can tell in one line when a message was written for a thousand people, and one
wrong claim about their company ends the conversation.

### What it does

`yc-outreach` takes YC company links and does the research a careful person would do by hand:
it finds the founders, finds and checks their email addresses, writes a short brief on each
company, decides the order in which to contact the founders, and drafts one message per channel.
A human reviews every draft, in Slack, and approves, asks for changes, or rejects it. Only then
is anything sent, one founder per day.

### Why it is built this way

- **Every claim has a source.** Briefs and drafts may only use facts the pipeline fetched, each with a URL.
- **Every email has a provenance.** Published, pattern-matched, finder or guess, plus a confidence level. Low confidence is never sent.
- **A human approves every send.** The system drafts, checks and queues. It never decides to contact someone.
- **No means no, forever.** An unsubscribe or "not interested" stops contact on every channel, permanently.

### Challenges

- **Wrong facts.** Language models invent details. The draft gate rejects any number or claim that no fetched fact and no offer text supports.
- **Never sending twice.** A durable claim is written before the mailer is called, so a crash or retry can never send the same email again.
- **Spoofed replies.** A bounce or opt-out only counts when it really cites a message we sent.
- **Testing without emailing real people.** Demo mode sends every email only to the operator, on the same live system.

## Features

- Intake from YC links, a screenshot, a hand-added company, or rows pasted into Airtable.
- Founder research from the public YC page and the company website, with up to 8 sourced facts.
- Email waterfall: published address, a proven pattern, finder APIs, then a research agent. Never invents an address.
- Email verification with Reoon, then MillionVerifier on unknowns.
- Five-line brief (ICP, GTM motion, stage, signal, hook) and a pitch order across founders.
- Four drafts per founder: email, LinkedIn note, LinkedIn DM, X DM.
- Automatic draft gate: a company fact, one call to action, length caps, no placeholders, no invented numbers, no dashes.
- Per-draft review in Slack: Approve, Request changes (redraft with your note), Reject (with a reason).
- Reply tracking by webhook and by daily sync: replies are classified, opt-outs suppress every channel, real bounces only.
- Daily automation on Temporal Cloud: one founder per company per day, pauses and stops driven by replies.
- Failure alerts in a private Slack channel, error tracking in Sentry, and `outreach failures` for a report with the fix.
- Optional CRM view in Attio (off by default).
- Read-only dashboard of today's drafts and their gate result.
- Demo mode: the full flow runs, but every email goes only to the operator.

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
    H -- fail --> J[rewrite once] --> H
    H -- pass --> I[Slack review]
    I -- request changes --> G
    I --> K((Operator approves))
    K --> L[send]
    L --> M[replies]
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
| **review** | Each draft is posted to Slack on its own. Approve marks it approved; Request changes redrafts that draft only; Reject records the reason. |
| **send** | Approved emails only, through every guardrail, with a durable claim so an email is never sent twice. |
| **replies** | Classifies replies, applies opt-outs on every channel, records real bounces only. |

Each stage is idempotent: re-running skips finished work (`record_id:stage`) and never spends API credits twice.

## Built with

| Concern | Default | Alternatives |
|---|---|---|
| Language | Python 3.12, uv, pydantic v2, typer | |
| LLM | Fireworks (OpenAI-compatible) | Cloudflare AI Gateway with BYOK ([docs](docs/ai-gateway.md)) |
| Research | Tavily | Exa, Bright Data |
| Email finding | Published, pattern, GetProspect | Prospeo, Hunter, Exa agent |
| Verification | Reoon | MillionVerifier |
| Store | Airtable | In-memory (dry runs) |
| Mail | AgentMail | Any `Mailer` implementation |
| Review and alerts | Slack | stdout |
| Orchestration | CLI | Temporal Cloud ([docs](docs/temporal.md)) |
| Hosting | Render ([docs](docs/render.md)) | |
| Second-opinion checks | Rules | Jev ([docs](docs/jev.md)) |
| Error tracking | Sentry | off when `SENTRY_DSN` is empty |
| CRM view | none | Attio |

Every vendor sits behind a Protocol, so any one can be swapped in `config/settings.yaml`.
Models are chosen per role (`brain-fast`, `brain-cheap`, `brain-vision`, `brain-writer`), every
LLM answer is parsed into a pydantic model, and a parse failure is retried once before going to a human.

## How to install and run

**Requirements:** Python 3.12, [uv](https://docs.astral.sh/uv/), an Airtable base, and API keys for the providers you enable.

```bash
git clone https://github.com/niihhhall/yc-outreach.git
cd yc-outreach
uv sync
cp .env.example .env                 # Windows: Copy-Item .env.example .env
uv run outreach check-config         # validates config/*.yaml and tells you what is missing
```

1. **Create the Airtable tables** listed in [`.kiro/specs/yc-outreach/design.md`](.kiro/specs/yc-outreach/design.md) (Data section). Field names are exact.
2. **Fill the keys** you need in `.env`. Every key is optional until the stage that uses it runs. Never commit `.env`.
3. **Set your sender** in `config/guardrails.yaml`: `email.warmed_domains` and `compliance.postal_address`. Sends stay blocked until both are set.
4. **Set your offer** per role in `config/playbook.yaml`, or per founder in the Airtable `founders.offer` field. A founder with no offer is not drafted.

## How to use

Run the pipeline. It never sends:

```bash
uv run outreach run --input urls.txt            # intake, research, emails, brief
uv run outreach run --input urls.txt --draft    # ... plus drafts and the gate
```

You can also paste YC links straight into the Airtable `companies.yc_url` column and run
`uv run outreach run`; the row is filled in place. For a company with no YC page (your own,
or a test company), use `uv run outreach intake-manual`.

Review and approve drafts (tick `approved` in Airtable, or use the Slack buttons in Phase 2), then send:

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
| `outreach intake-manual` | Add a company that has no YC page. |
| `outreach draft --company-id ID` · `gate --company-id ID` | Draft and check one company. |
| `outreach status` | Progress per company, no founder names or emails printed. |
| `outreach notify` | Approval summary to Slack, or the terminal. |
| `outreach send --approved [--dry-run]` | Send approved emails that pass every guardrail. |
| `outreach sync-replies` | Replies, bounces and opt-outs from the inbox. |
| `outreach report` | Sent, replies, bounces and opt-outs by company, role and copy source. |
| `outreach failures` | Failed stage runs by stage and error class, with the fix (ids only). |
| `outreach suppress --email ADDR --reason unsubscribe` | Stop all contact with a person forever. |
| `outreach worker --queue pipeline` · `schedule apply` | Phase 2 Temporal worker and daily schedule. |
| `outreach web [--port N]` | Phase 2 webhooks, Slack review and read-only dashboard ([docs](docs/web.md)). |
| `outreach check-config` | Validate configuration and list warnings. |
| `outreach sandbox status` | Sandbox ON/OFF, the target inbox and the ledger counts ([docs](docs/sandbox.md)). |
| `outreach sandbox cleanup [--dry-run]` | Delete what the local sandbox created, restore what it changed. |

### Demo mode (sandbox)

Set `SANDBOX_EMAIL` to run the full flow without emailing a real person: every email goes to
that one inbox with a `[SANDBOX]` subject. All other guardrails still apply.

- **Locally**, every Airtable write is recorded in a ledger, and `outreach sandbox cleanup` undoes it.
- **On Render**, the same switch runs with `SANDBOX_ALLOW_CLOUD=true` and `SANDBOX_LEDGER=false`: one live environment, real data kept, every email still goes only to the operator. These switches live only in the Render dashboard, never in `render.yaml`.

Runbooks: [docs/sandbox.md](docs/sandbox.md) and [docs/render.md](docs/render.md) section 9.

## Running every day (Phase 2)

Phase 2 turns the CLI into a durable daily process on [Temporal](https://temporal.io):

- **`daily_batch`** runs every evening at 19:00 Asia/Kolkata and starts one workflow per company, never twice for the same one.
- **`founder_sequence`** runs the pipeline, posts each draft to Slack for review, waits for approval, then contacts one founder per day in pitch order.
- **Reply signals** decide what happens next: unsubscribe or not interested stops everything, "not now" pauses 30 days, interested or a referral stops and alerts you.

```bash
uv run outreach worker --queue pipeline   # needs TEMPORAL_* plus the provider keys (fails fast, names only)
uv run outreach worker --check            # env + Temporal connectivity smoke test, exit 0/1/2
uv run outreach schedule apply            # create or update the daily schedule
uv run outreach web                       # webhooks + Slack review + dashboard on $PORT
```

Both services run on Render from the Blueprint `render.yaml`: the pipeline worker
([docs/render.md](docs/render.md)) and the web service for AgentMail replies and bounces, Slack
review buttons, Context.dev events and the dashboard ([docs/web.md](docs/web.md)). When something
fails, the alert names the step, the error class and the fix: see [docs/troubleshooting.md](docs/troubleshooting.md).

## Guardrails

The rules live in [`config/guardrails.yaml`](config/guardrails.yaml) and are enforced in code, with tests. They are not suggestions.

| Rule | Enforcement |
|---|---|
| No send without approval | Checked on every send, after a fresh read of the draft, plus a gate re-check. |
| Max 20 emails per sending domain per day | Counted in the operator's timezone, safe across midnight. |
| One founder per company per day | Later emails may name earlier contacts only if they were really emailed. |
| Warmed custom domain only | SPF and DMARC (and DKIM when configured) are checked; shared inbox domains are refused. |
| Fresh address check before sending | A missing verifier key blocks real sends instead of skipping the check. |
| Never email twice | A durable claim is written before the mailer is called; unresolved sends need a human. |
| Opt-outs are permanent | Stored as hashed email, LinkedIn and X identities, kept even if the founder record is deleted. |
| Spoof-resistant bounces | Only real delivery notices that cite a message we sent can mark an address invalid. |
| CAN-SPAM footer | Every email carries an unsubscribe line, a postal address and a `List-Unsubscribe` header. |
| Social caps | LinkedIn 15 invites a day, X 10 DMs a day, random gaps, daytime only, stop on any security page. |
| No dashes in generated text | Em and en dashes are cleaned and then rejected, in drafts, docs and code. |
| No personal data in logs | Logs, alerts and Sentry carry ids and error classes only. |

## Project structure

```text
src/outreach/
  domain/      pure models and rules: stages, gate, replies, review, pitch order, text
  adapters/    Protocols: LLM, Store, Researcher, EmailFinder, Verifier, Mailer, Notifier, CRM
  services/    vendor clients behind those Protocols (Airtable, Fireworks, Tavily, Exa, Attio, ...)
  actions/     one module per stage; imports adapters only, never a vendor SDK
  workflows/   Temporal workflows: deterministic, no I/O
  workers/     Temporal activities and worker entrypoint
  web/         FastAPI webhooks (AgentMail, Slack, Context.dev) and the read-only dashboard
  sandbox/     demo mode: recipient override, ledger and cleanup
  cli.py       the `outreach` command
config/        settings.yaml (providers, models per role), guardrails.yaml, playbook.yaml
docs/          runbooks and test checklists
.kiro/         steering rules, the spec, skills and the generated code map
```

A short summary of every module is in [`.kiro/steering/codemap.md`](.kiro/steering/codemap.md), generated by `scripts/codemap.py`.

## Tests

```bash
uv sync
uv run pre-commit install                      # gitleaks + ruff on every commit
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest -m "not live and not temporal"   # unit tests, no network
uv run pytest -m "temporal and not live"       # workflows on the Temporal time-skipping server
uv run pytest -m live                          # real vendors; needs .env and a scratch Airtable base
uv run python scripts/codemap.py               # regenerate the code map (a unit test fails if stale)
```

CI runs gitleaks, ruff, mypy and both offline test suites on every push and pull request.
Every fix comes with a regression test that fails before it.

## Status and roadmap

| Status | Item |
|---|---|
| Done | Phase 1 pipeline, CLI, guardrails, reply tracking |
| Done | Cloudflare AI Gateway routes |
| Done | Temporal workflows and schedule |
| Done | Render worker and web service |
| Done | Webhooks and dashboard |
| Done | Jev gate and reply triage, opt-in via `providers.gate` / `providers.replies` (default `rules`) |
| Done | Demo mode on one live environment |
| Done | Slack draft review: Approve, Request changes, Reject |
| Done | Failure alerts, Sentry and `outreach failures` |
| Done | Attio CRM view (off by default) |
| Next | Tune the Jev draft gate |
| Planned | Demo run on 6 companies, ramp to 20 founders a day |
| Planned | Careers-page monitors (Context.dev) |
| Planned | Opt-in social plugin for LinkedIn and X |

## How to contribute

Issues and pull requests are welcome.

1. Read [`CONTEXT.md`](CONTEXT.md) for the vocabulary and [`.kiro/steering/`](.kiro/steering) for the project rules.
2. Write the failing test first, then the fix.
3. Keep actions free of vendor SDKs, keep workflow code deterministic, and never use an em or en dash.
4. Run the full check list in [Tests](#tests) before opening a pull request.

Every pull request is reviewed by AI reviewers plus CI. Their results are posted to the linked
Linear issue automatically by [`review-to-linear.yml`](.github/workflows/review-to-linear.yml).

## Responsible use

This project contacts real people. Please use it the way it was designed:

- Respect each platform's terms. The social plugin is **off by default** (`SOCIAL_ENABLED=false`); LinkedIn and X restrict automation, so use it at your own risk.
- Follow the email laws that apply to you (CAN-SPAM, GDPR, CASL). The footer and opt-out handling help, they do not replace your own judgement.
- Keep personal data only as long as you need it (`data.retention_days`, default 90). Never commit `.env`, founder data or replies; gitleaks runs in pre-commit and CI.

## Credits

Built by [Nihal Mishra](https://github.com/niihhhall).

- Public company data from [yc-oss/api](https://github.com/yc-oss/api), a daily snapshot of public YC companies.
- README structure follows freeCodeCamp's guide [How to Write a Good README File for Your GitHub Project](https://www.freecodecamp.org/news/how-to-write-a-good-readme-file/).

## License

[MIT](LICENSE) © 2026 Nihal Mishra
