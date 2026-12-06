---
inclusion: always
---
# Build queue (source of truth after any chat summary)

Set by the operator on 2026-10-24. Linear (project YC Outreach Pipeline) and this file are the record. If a chat summary and this file disagree, this file and Linear win. Read this file at the start of every session and after every summary, then tell the operator which item is next.

Reminder for every session: items 1, 1b, 2 and 11 were added by the operator on purpose (Slack draft review, PR alerts in the Linear inbox, failure tracking, memory setup). Do not drop them. Do not create or cancel Linear issues unless the operator says so.

## Order

| # | Item | Linear | Note |
|---|---|---|---|
| 1 | Slack draft review: full draft in Slack, Approve ticks `approved` in the store | MARKEYE-92 | DONE 2026-10-26: slice C (PR 27, merged as 4bd3b68: Request changes, Redraft after reject, per-draft approval, gate re-check before send) deployed to web and worker; slice D docs pushed; checklist section E passed end to end on "Markeye E2E" (4 channels, change rounds, reject, approve, send, `interested` reply). Open edges, unit tests only: 3-round human queue, empty note refusal, Redraft with a note clicked live. Removes the Airtable trip and the approval order mistake. Decided 2026-10-25: one draft at a time (email, LinkedIn note, LinkedIn DM, X DM each separate), buttons Approve, Request changes (note, redraft that draft only), Reject (reason). Details in the Linear issue. Test checklist (track checked, fixed, remaining): docs/slack-review-test-checklist.md; after all slices, run the whole checklist end to end (section E). Slices: A review fields (DONE 2026-10-25: PR 22 merged as 4adab14, tested live on Airtable, deployed to Render web and worker, both live), B Approve and Reject buttons (CODE DONE 2026-10-25: PR 23 merged as 834ba08, SLACK_BOT_TOKEN set on the web service, deployed to Render web and worker, both live; live Slack test 2026-10-25 found slow clicks, findings 7 to 12 in the checklist), B2 fast clicks (DONE 2026-10-25: PR 24 merged as 2e31060, PR 26 edit logging merged as 769a5ce, web deployed, section B passed live), C Request changes (also: Redraft with feedback after a reject, per-draft approval decision), D docs. DONE 2026-10-25 (verified through the schema API): the operator added five columns to the Airtable `drafts` table: review_status (single select: pending, approved, changes_requested, rejected), review_note (long text), reviewed_by (text), reviewed_at (date with time, UTC), review_round (integer). Without them every draft write fails |
| 1b | PR lifecycle alerts in the Linear inbox: PR opened, each bot score, each review loop round, clean or paused, merged; posted by a Markeye Bot identity that @mentions the operator | MARKEYE-93 | DONE 2026-10-25: PR 25 merged as e57d9df, markeye-bot OAuth app and GitHub secrets set, alerts reach the operator's Linear inbox. Added by the operator 2026-10-25. Option 1 = operator turns on Linear Code & reviews notifications. Option 2 = code, needs a Linear OAuth app token (actor=app) as a GitHub secret from the operator |
| 2 | Failure tracking: run record per stage, Slack failure alert, troubleshooting guide, `outreach failures` | MARKEYE-91 | DONE 2026-10-26: PR 28 (0682b44, alerts to #yc-outreach-alerts, Sentry) and PR 29 (4140497, Airtable `runs` table, `outreach failures`), both deployed to web and worker. `runs.reason` is never written (operator: error class only). Ids only, no founder data in logs or alerts |
| 3 | Atomic reply events (webhook and `sync-replies` must not insert the same reply twice) | MARKEYE-82 | DONE 2026-10-26: PR 30 merged as 6d2a4a5, deployed. One event row per payload_ref (lookup, then Airtable upsert), bounded dashboard reads, find_draft_by_message_id returns None for impossible ids, signaler timeout order |
| 4 | Draft quality: Jev gate tuning, and inferences the rules gate cannot catch | MARKEYE-88 | DONE 2026-10-29: PR 32 merged as 5156812 (Alex 5/5; Greptile did not answer, operator said use the bots that answer). Placeholder and claims asked as "is something wrong"; switch `jev.gate_threshold` 0.6 or 0.8, set 0.6 on the operator's order. Eval: 0.6 gives 0 good flagged, 0 bad missed. Jev still OFF (`providers.gate: rules`) until the operator says to turn it on. Not deployed to Render yet (config only matters once Jev is on) |
| 5 | T13: demo run on 6 companies | MARKEYE-22 | YC list LOADED 2026-10-29 on the operator's order: all 1,457 ACTIVE companies of the 2025, 2026 and 2027 batches (yc-oss snapshot of that day) are in Airtable `companies` at stage `intake` (intake only: no research, emails, drafts or sends; ledger off, data kept). Founders loaded 2026-10-29 from the public YC pages only (no website research, no LLM, no credits; company stage left at intake, so the real research stage still runs later and skips stored founders): 2,823 founders on 1,441 companies, 2,807 with LinkedIn, 1,649 with X, 0 duplicates; 16 companies list no active founders on YC. Emails 2026-10-29: first 20 founders of the operator's Airtable view `2027` (10 Winter 2027 companies), run with `.agents/tasks/emails_view.py 2027 20` (git-ignored): 18 emails (3 confirmed, 1 high, 14 medium; 16 on catch-all domains), 2 none. Those 10 companies are still at stage intake: research, brief, drafts (needs an offer per founder) and the Slack review come before any send. Still needs: which 6 to demo, and the demo offer on each founder row. No Schedule exists, so nothing starts on its own |
| 6 | T21: ramp to 20 per day | MARKEYE-30 | After the demo works |
| 7 | T19: Context.dev monitors (careers pages) | MARKEYE-28 | Idea: build after the offer |
| 8 | Attio CRM adapter | MARKEYE-85 | DONE 2026-10-26 (done early on the operator's order): PR 31 merged as 6aeb5b3, deployed. Write-only view, OFF until `providers.crm: attio` is set and ATTIO_API_KEY is on both Render services |
| 9 | Small follow-ups: past ISO return date and JevClient close, rare Temporal test flake | MARKEYE-83, MARKEYE-80 | DONE 2026-10-29: PR 33 (a898b0a) and PR 34 (a77295c), both Alex 5/5. The flake was a hang inside the Temporal time-skipping test server; it is contained (60 s limit, one server per test, one rerun on a hang), root cause not found |
| 10 | T20: social plugin (opt-in, off by default) | MARKEYE-29 | Most risk, late |
| 11 | Memory setup: Agent Memory MCP (basic mode), save hook, decision log, chat export | MARKEYE-90 | DONE 2026-10-29 on the operator's order: `memory` MCP server (mcp-agent-memory 1.1.1, basic mode) in `~/.kiro/settings/mcp.json`, rule `.kiro/steering/memory.md`, hooks `.kiro/hooks/memory-save-on-stop.json` and `memory-handover-before-summary.json`, log `docs/decisions.md` |

## Job outreach (operator's own GTM internship or junior role, 2026-10-29)

Goal: pitch YC founders who are hiring and those who are not, then GTM agencies (docs/decisions.md). Steps 1 and 2 DONE 2026-10-29 (read and label only, nothing sent), script `.agents/tasks/hiring_label.py` (git-ignored, resumable, 1 YC page a second):
- Airtable `companies`: new columns hiring, remote, open_jobs, gtm_jobs, intern_jobs, gtm_roles, jobs_url, jobs_checked_at; `founders`: read-only lookups hiring, remote, gtm_jobs, intern_jobs (design.md).
- Result on 1,457 companies: 448 hiring, all 448 jobs pages read (0 unreadable). Group A (GTM role open) 172 companies, 310 GTM roles, 32 of them remote; 66 companies with an internship open, 37 of them also GTM. Group B (hiring, no GTM role) 276. Group C (not hiring) 1,008.
- Next (waiting on the operator): one offer line per group, then drafts in demo mode. Agencies need a non-YC source. Real sends need go-live (MARKEYE-33).

## After the builds, in this order

1. MARKEYE-33: the real offer, proof, sender, postal address, warmed sending domain, and `markeye.space` SPF (add `include:_spf.google.com`) and DKIM. The operator deferred this on purpose to the end.
2. Go-live: remove `SANDBOX_EMAIL`, `SANDBOX_ALLOW_CLOUD`, `SANDBOX_LEDGER` from both Render services and redeploy; run `outreach schedule apply`. The YC list is ALREADY loaded (1,457 companies at intake, see item 5), so the first `daily_batch` after `schedule apply` starts `sequence.companies_per_day` (5) of them that same evening. Decide the order and the research budget before applying the Schedule.
3. MARKEYE-79: make the repo public. Operator decision 2026-10-29: the very last step, after go-live. Checklist is a comment on MARKEYE-79 (rotate keys, remove the real Plyxl founder lines from two skill files, full-history secret scan, preferred route: a fresh public repo with one clean commit).

## Housekeeping

- Done 2026-10-29: README rewritten (freeCodeCamp structure) and GitHub About text and topics updated; 14 fully empty rows deleted from Airtable `founders`; read-only `founders.batch` lookup column added (design.md Data section).
- Linear updated for the 2026-10-29 list load: comment on MARKEYE-22 with the numbers.
- Research budget before T13/T21: the research stage spends Tavily credits per company website (`limits.tavily_credits` 32 a day), so about 15 companies a day can be researched on the free plan.
- Founder personal data retention: about 2,800 founders are stored; `data.retention_days` is 90 but no deletion job exists yet.
- Operator still to do: delete the Render API key and remove `RENDER_API_KEY` from `.env`; rotate the Bright Data zone password and the Slack Verification Token.

## What is already done (so nobody asks the operator again)

Phase 1 and Phase 2 are built and merged. The sandbox test passed. The system runs on Render, Temporal Cloud and the shared Airtable base in demo mode (every email goes only to the operator). The operator's own company (Markeye) is loaded and the first end-to-end run worked, including the `interested` reply. The operator already entered the demo offer on the founder row; the real offer is deferred (MARKEYE-33).
