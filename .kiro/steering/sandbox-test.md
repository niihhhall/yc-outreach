---
inclusion: always
---
# Demo mode on one environment (MARKEYE-86 passed, MARKEYE-89 live)

The full sandbox test (Godpack, MARKEYE-86) passed and its 20 findings are fixed. The system now runs on Render + Temporal Cloud + the shared Airtable base in demo mode: every email goes only to the operator (`SANDBOX_EMAIL`). Runbooks: `docs/sandbox.md`, `docs/render.md` section 9. Checklist (history): `docs/sandbox-test-checklist.md`.

Rules while demo mode is on:
- One environment. No copy of the Airtable base, no second Slack app, no separate sandbox deployment.
- `SANDBOX_EMAIL`, `SANDBOX_ALLOW_CLOUD`, `SANDBOX_LEDGER` are set only in the Render dashboard/API, never in `render.yaml`.
- Never commit `config/playbook.yaml` (it holds the offer) or any real founder data. The demo offer lives on the founder row in Airtable (`founders.offer`).
- Approval order: tick `approved` in Airtable first, then press Approve sends in Slack.
- Run `send` and `send --dry-run` one at a time, never in parallel.
- A failed stage stops the run. Report it, then fix it as its own commit with a regression test.
- Replies must come from an authenticated sender (Gmail). `markeye.space` mail is hidden by AgentMail until its SPF/DKIM is fixed.
- No hard-coded lines in messages. An offer term (price, trial, guarantee, timeline) appears only if the operator wrote it in the offer or proof. The gate rejects promises and market claims that no fact or offer text supports.
- Opt-out replies suppress real records permanently: test them only on the operator's own record.
- Add companies with `outreach intake-manual` (own company) or by pasting rows in Airtable. Load the YC list only when the operator says so.
- Do not touch the other Render services (`alexreview-ai`, `omnichy-web`, `markeye-whatsapp-agent`, `codeverity-backend`).

## Current state (2026-10-29)

Live: `outreach-web` and `outreach-pipeline-worker` on Render, AgentMail webhook and Slack interactivity pointed at the web service. First end-to-end run on Markeye worked (draft, Slack approve, send, reply `interested`), and the Slack draft review checklist passed end to end (MARKEYE-92). No Temporal schedule exists.

YC list loaded on the operator's order (2026-10-29): 1,457 active companies of the 2025 to 2027 batches at stage `intake`, plus 2,823 founders (2,807 with LinkedIn) read from the public YC pages only. Nothing was researched, drafted or sent. Applying the Schedule starts 5 of them per day, so do not run `outreach schedule apply` before go-live.

Before go-live: offer, proof, sender, postal address, warmed domain, `markeye.space` SPF/DKIM (MARKEYE-33); remove the three sandbox switches from both Render services and redeploy; then `outreach schedule apply`.

Open items: Jev gate tuning (MARKEYE-88, gate stays off); Context.dev signals (T19, MARKEYE-28); 6-company demo (T13, MARKEYE-22); social plugin (T20) and ramp (T21); bounce is covered by unit tests only. Operator still to rotate the Bright Data zone password and the Slack Verification Token, and delete the Render API key.
