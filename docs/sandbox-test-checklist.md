# Sandbox test checklist (end to end, one company)

Tracked in Linear as MARKEYE-86. Updated after every step while the test runs.
Company under test: Godpack (`https://www.ycombinator.com/companies/godpack`).
Rule for the whole test: no email goes to a real founder. Every email goes to the sandbox address.
Status marks: `[x]` done and working, `[~]` done with a problem (see Findings), `[ ]` not yet, `[-]` skipped on purpose.

Process rules for this test:

1. One stage at a time. After each stage, read the result and write it here.
2. Every fix is its own commit on branch `markeye-86-e2e-sandbox-test`, with a regression test.
3. After each fix, update this file and `.kiro/steering/sandbox-test.md`.
4. A stage that fails stops the run. No silent workarounds.

## A. Setup

- [x] A1 Sandbox mode on, target inbox set, ledger counts entries
- [x] A2 Local Temporal server starts (port 7233)
- [x] A3 Demo offer in `config/playbook.yaml` (local only, never committed)
- [x] A4 Godpack records deleted from Airtable (company, founders, drafts, events), other companies untouched
- [x] A5 Suppression entries checked: none belongs to a Godpack founder

## B. Pipeline stages, from the URL

- [x] B1 Intake: the URL creates a new company record (not a duplicate)
- [x] B2 Research: founders with name, title, LinkedIn, X; up to 8 sourced facts
- [~] B3 Emails: each founder gets an email with source, verifier status and confidence, or an honest "not found" (both found by finder tools, catch-all, medium; rerun with Bright Data open found no published address, finding 7)
- [x] B4 Brief: 5 lines (ICP, GTM motion, stage, signal, hook), facts only (each line cites f2, f4, f6, f7, f8)
- [x] B5 Pitch order: GTM owner, CEO, President/COO, CTO, others (no GTM owner, so CEO 1, CTO 2)
- [x] B6 Draft: email, LinkedIn note, LinkedIn DM, X DM per founder; no dashes; no invented claims (8 drafts, redone after fixes 3 and 9; no fixed lines, facts and numbers match)
- [x] B7 Gate: every draft checked, failures explained, nothing approved by the gate (8 of 8 pass after the new unsupported_claim rule)

## C. Approval and sending

- [x] C1 Operator ticks `approved` on one email draft
- [x] C2 `send --approved --dry-run` previews the send
- [x] C3 Real send arrives in the sandbox inbox with `[SANDBOX]` subject and first line (the Godpack CTO email arrived in Gmail, no trial line, no dashes)
- [x] C4 The same draft cannot be sent twice (dry run after the send shows 0)
- [x] C5 A draft with unfilled `{{...}}` placeholders is blocked at send (seen on Plyxl)
- [x] C6 Second founder of the same company is not emailed the same day (the CEO was blocked with company_already_emailed_today after the CTO was sent)

## D. Replies

- [x] D1 Reply sync reads the inbox (needs the `after` fix, committed)
- [x] D2 Reply `interested` is classified as interested
- [x] D3 Reply `unsubscribe` suppresses the founder on every channel (the CTO: email, LinkedIn and X all suppressed; the CEO untouched)
- [ ] D4 Bounce is recorded and suppresses that address (unit tests only, or a live bounce)
- [x] D5 A suppressed founder is skipped by a re-run (needed fix 10: the draft stage did not check suppression)

## E. Temporal (local server)

- [x] E1 Worker starts and passes `worker --check` against the local server (env overrides: localhost:7233, namespace default, no API key)
- [x] E2 `founder_sequence` for Godpack runs: stages skipped as already done, approval wait, approve signal, send deferred with company_already_emailed_today, one-day timer started. Redraft resets approval (the CEO needed a fresh tick)
- [x] E3 A reply signal reaches the running workflow (not_interested: status stopped, stop_reason reply:not_interested)
- [x] E4 Cancel works; `daily_batch` is never started (daily_batch never started; a waiting run was cancelled and showed Canceled in the history)

## F. Web, Slack, webhooks

- [x] F1 Web service starts; dashboard needs basic auth; bad webhook calls return 401 or 413
- [x] F2 Slack approval alert is posted (one per workflow run in #yc-outreach, plus the reply alerts)
- [x] F3 Slack Approve button reaches the workflow (tunnel and Interactivity URL; Socket Mode had to be turned off first; click logged, approve signal sent, workflow approved=true)
- [x] F4 AgentMail webhook delivers a reply (live: webhook 200, reply recorded and triaged as interested, reply signal reached the workflow, status stopped with reply:interested) (tunnel, `AGENTMAIL_WEBHOOK_SECRET`; webhook created through the API for the sandbox inbox only, secret kept in a temp file)

## G. Optional

- [~] G1 Jev gate (`providers.gate: jev`) on one run (works technically, 4 questions per draft in about 0.3 s each, but 0 of 7 Godpack drafts passed; finding 12)
- [-] G2 Screenshot intake (needs a screenshot; test separately)
- [-] G3 LinkedIn and X sending (social plugin is off by design; drafts only)

## H. End of test

- [x] H1 `sandbox cleanup --dry-run` shown to the operator (needed fix 13; clean after it: 44 delete, 17 restore, 12 gone, 0 errors)
- [ ] H2 Real cleanup after the operator says yes
- [ ] H3 Still-approved drafts unticked, `SANDBOX_EMAIL` removed from `.env`, `config/playbook.yaml` reverted

## Findings

| # | Finding | Status |
|---|---|---|
| 1 | `sync-replies` got HTTP 400 from AgentMail on every run after the first: cursor sent as `+00:00` | Fixed (commit `a89cebc`), test extended |
| 2 | Replies from `markeye.space` are hidden by AgentMail as unauthenticated (no DKIM, SPF without Google). The code ignoring them is correct | Open: fix DNS before real sending. Test replies come from Gmail |
| 3 | The trial line "Free 2 week trial, stop if there is no result" was hard-coded in the draft prompt and sent to every founder | Fixed (commit `3e79782`): prompt no longer has it; terms only if written in the operator's offer or proof; the "2" is no longer a free number. Tests added |
| 4 | Earlier demo data: 14 founders, all LinkedIn, 10 with X, 11 with email, all emails from a finder tool, all `medium` confidence. Godpack CEO and Rote founders have no email. The 22 October run used up Hunter (5 of 5) and guess checks (30 of 30) | Open: re-measure on the Godpack run (stage B3) |
| 5 | Running `send` and `send --dry-run` in parallel gives a misleading dry run | Operator note: run them one at a time |
| 7 | Godpack run: Bright Data (Web Unlocker and SERP) fails with ip_forbidden, so the published-address search never runs. Both emails came from finder tools (Hunter, GetProspect), both on catch-all domains, so medium is the ceiling | Fixed in the Bright Data dashboard (IP allowlist cleared on both zones, so a changing IP no longer matters). Rerun: no published address found, result unchanged. Rotate the unlocker zone password (it was shown in a screenshot) |
| 8 | Godpack CEO had no email in the 22 October run and has one now (Hunter), consistent with the exhausted daily budgets then | Closed: budget, not logic |
| 9 | The gate passed an unsupported claim ("collectors rarely get to see odds tables") and a promise | Fixed (commit `600301a`): new `unsupported_claim` rule. A watched promise or claim word (free, trial, guarantee, discount, no result, rarely, usually, always, never, best, ...) must appear in a fact or the offer or proof. Next level (meaning, not words): Jev `claims_supported`, try in G1 |
| 10 | The draft stage never checked suppression: after an unsubscribe a re-run or --redraft would write fresh drafts for that founder and put them back in the approval queue (the send step would still block the email) | Fixed (commit 705c3b1): suppressed founders return channels=[] with note suppressed before any model call. Live check on Godpack: the CTO got no channels. Test added |
| 11 | The Slack Approve button gave no visible feedback: the service answered a bare ok and never edited the message | Fixed (commit `f2ee996`, MARKEYE-87): the alert is edited through the click response_url to Approved by <user> at <time> with the button removed; best-effort, Slack-only URLs. Verified live. Operator notes: Socket Mode must be off for the Request URL; alerts from earlier runs keep their button |
| 12 | Jev gate on Godpack: 0 of 7 drafts passed. 
o_placeholder failed on LinkedIn notes with no placeholder in them, and claims_supported failed on most drafts, including ones written straight from the facts. All went to the human queue (unchecked). The rules gate (with fixes 3, 9) passed the same 7 | Open: do not turn Jev on yet. Tune the question wording and threshold against a labelled set of good and bad drafts (MARKEYE-88). The rules gate stays the default |
| 13 | Airtable answers HTTP 403 INVALID_PERMISSIONS_OR_MODEL_NOT_FOUND, not 404, for a record that no longer exists. Every 403 was an AuthError, so the cleanup dry run showed 12 errors on rows that were already deleted | Fixed (commit after  7fa2d3): a record-level 403 with that exact error type is followed by one table read; if it works the record is gone (NotFoundError), if not it stays AuthError. Five tests |
| 14 | PR review (Alex P1, Greptile P1): the Slack route awaited the alert edit before its 200, so a slow Slack call could miss Slack's 3 second window and show a failed click after a successful approval | Fixed (commit bbfb88): the 200 is sent first and the edit runs as a background task; ASGI-level test asserts the order |
| 15 | PR review (Greptile P1): a token that can read but not delete gets the same 403 on a DELETE, so the table read alone made cleanup call a still existing record gone and drop its ledger entry | Fixed (commit 6ec0677): for a write the exact record is read first; if it answers the failure stays an AuthError. Tests for a gone record, a denied DELETE and a denied PATCH |
| 16 | PR review (Alex P1): the gate matched rarely and usually but not rare, usual or first, though the writer prompt forbids all of them | Fixed: patterns cover rare/rarely, usual/usually and first; a test ties the prompt wording to the gate |
| 17 | PR review (Alex P1): the claim check ran on raw text, so an operator gift link like /free-guide tripped unsupported_claim | Fixed: URLs are removed before the claim check; prose next to a link is still checked |
| 18 | PR review (Alex P2): a failed disambiguation read in the Airtable 403 handling replaced the real result with a retryable VendorError | Fixed: a failed probe falls back to the 403's own meaning; tests for both reads |
| 19 | PR review (Alex P2): building the Slack edit body sat outside the try, so an error there could 500 after a successful approval | Fixed: the body is built inside the guarded block; test |
| 20 | PR review (Greptile P1, round 3): if the exact-record read after a denied DELETE failed transiently, the code went on to the table read and called a possibly live record gone | Fixed: the record read is three-valued; only 403 or 404 means not there, anything else stays an AuthError. Test |
| 6 | Plyxl drafts keep `{{gift_url}}` and `{{proof}}` because no gift or proof exists | Open: MARKEYE-33 (offer, proof, sender, address) |

## Log

- 2026-10-24: worker, web, tunnel stopped; test AgentMail webhook deleted. Cleanup dry run found 12 errors (finding 13), fixed; rerun shows 44 delete, 17 restore, 12 gone, 0 errors. Waiting for the operator's yes before the real cleanup.
- 2026-10-24: Jev gate tried on Godpack, then switched back to rules (config/settings.yaml restored, nothing committed): Jev passed 0 of 7 drafts (finding 12).
- 2026-10-24: F4 verified: a Gmail reply arrived through the AgentMail webhook and the tunnel, was triaged as interested and stopped the Godpack workflow, with no sync-replies run.
- 2026-10-24: built MARKEYE-87 (alert edited after a click), 1164 unit and 23 Temporal tests green; live click showed Approved by @operator with the button removed. Cancelled a waiting workflow (E4).
- 2026-10-24: Slack Interactivity Request URL set (after turning Socket Mode off); Approve sends pressed twice on the live alert: both clicks reached the web service (approver allowed), approve signal sent, workflow approved. No visible change in Slack (finding 11).
- 2026-10-24: web service and cloudflared tunnel up; AgentMail webhook created for the sandbox inbox (message.received, message.bounced); security probes: unsigned webhooks 401, dashboard without login 401, 300KB body 413, healthz 200.
- 2026-10-24: Temporal on the local server: worker check ok, two founder_sequence runs. Run 1 skipped every finished stage and found nothing approved. Run 2 (CEO approved) deferred the send for a day (one founder a day), then a not_interested reply signal stopped it. The CEO's email is still ticked approved in Airtable: untick it at cleanup.
- 2026-10-24: unsubscribe reply from Gmail read and the CTO suppressed on email, LinkedIn and X. Found and fixed the draft stage ignoring suppression (finding 10). The CEO's drafts were rewritten by the redraft: untick approved on them again before any send.
- 2026-10-24: The Godpack CTO email arrived in Gmail; reply 'yes interested' classified as interested; the CEO send blocked by company_already_emailed_today, as designed. Next: unsubscribe reply on the CTO's thread.
- 2026-10-24: Godpack CEO email approved, dry run, real send to the sandbox Gmail address. Next: operator checks the inbox, then replies interested and unsubscribe from Gmail.
- 2026-10-24: fixes 3 and 9 committed (hard-coded trial line removed, unsupported_claim gate rule). Godpack drafts rewritten and regated: 8 pass, trial line gone, one soft assumption left in the CTO email (collectors who already open packs).
- 2026-10-24: Godpack drafts written (8) and gated (8 pass). Read by hand: facts and numbers are right; the trial line is hard-coded; one unsupported claim in the CTO note.
- 2026-10-24: brief and pitch order done for Godpack: five lines, each tied to a sourced fact, CEO first then CTO.
- 2026-10-24: Bright Data allowlist cleared on mcp_unlocker and serp_api1; Godpack founders reset and emails rerun: same two finder emails, medium confidence, nothing published on the web.
- 2026-10-24: Godpack deleted (1 company, 2 founders, 7 drafts), intake created a new record, research found 2 founders (LinkedIn and X on both) and 8 sourced facts, emails found for both founders.
- 2026-10-24: first half tested on existing data (draft, gate, send, reply). Checklist rewritten to cover the whole flow from the URL.
