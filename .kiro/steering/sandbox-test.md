---
inclusion: always
---
# Sandbox test in progress (MARKEYE-86)

We are testing the full flow on one YC company (Godpack), from the pasted URL to reply handling, in sandbox mode. Checklist: `docs/sandbox-test-checklist.md`. Runbook: `docs/sandbox.md`.

Rules while this test runs:
- Run one stage at a time and show the operator what it found (founders, LinkedIn, X, emails with source and confidence, facts, drafts). Do not skip a stage because the record already exists.
- Delete only the Godpack records before the run. Do not wipe the other companies. Do not run `sandbox cleanup` until the end of the test.
- Every fix is its own commit on branch `markeye-86-e2e-sandbox-test`, with a regression test, then update the checklist (status marks and the Findings table) and this file.
- Never commit `config/playbook.yaml` (it holds the demo offer) or any real founder data.
- Run `send` and `send --dry-run` one at a time, never in parallel.
- A failed stage stops the run. Report it, then fix it as a separate commit.
- Replies must come from an authenticated sender (Gmail). `markeye.space` mail is hidden by AgentMail until its DNS is fixed.
- Sandbox processes use a local Temporal server: set `TEMPORAL_ADDRESS=localhost:7233`, `TEMPORAL_NAMESPACE=default`, `TEMPORAL_API_KEY=` as process env vars (never edit `.env` for this). Cloud stays for production.
- No hard-coded lines in messages. An offer term (price, trial, guarantee, timeline) appears only if the operator wrote it in the offer or proof. The gate rejects promises and market claims that no fact or offer text supports.

## Current state (2026-10-24)

Done and live-verified: intake, research, emails, brief, pitch order, drafts, gate, approval, dry run, send, reply sync, opt-out, one founder a day, Temporal on the local server (stages, approval, deferral, reply signal, cancel), web service security probes, Slack alert and Approve button, AgentMail webhook reply path, Jev gate (works, too strict, kept off).

Fixes made in this test (each its own commit, with tests): AgentMail scan cursor format, hard-coded trial line removed, `unsupported_claim` gate rule, suppressed founders get no new drafts, Slack alert edited after a click (MARKEYE-87), Airtable 403 for a deleted record read as gone.

Left: real `sandbox cleanup` (after the operator's yes), revert `config/playbook.yaml`, stop the local Temporal server, operator removes `SANDBOX_EMAIL` from `.env`, rotate the Bright Data zone password and the Slack Verification Token (both were shown in screenshots).

Open items outside this branch: `markeye.space` SPF and DKIM before real sending and the offer, proof, sender, address (MARKEYE-33); tune the Jev gate (MARKEYE-88); Context.dev signals and fact re-check (T19, MARKEYE-28); bounce is covered by unit tests only (no live bounce).
