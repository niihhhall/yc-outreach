# Slack draft review test checklist (MARKEYE-92)

Tracked in Linear as MARKEYE-92. Updated after every slice and every test step.
System under test: the one live system (Render web and worker, Temporal Cloud, shared Airtable base) in demo mode. Every email goes only to the operator.
Rule for the whole test: no email goes to a real founder. Test company: Markeye (the operator's own record).
Status marks: `[x]` done and working, `[~]` done with a problem (see Findings), `[ ]` not yet, `[-]` skipped on purpose.

Process rules:

1. One slice at a time: code on a branch, a PR, reviews by Alex and Macroscope, merge, deploy, then test.
2. After each slice, tick its rows here and add findings to the table at the bottom.
3. A failed check stops the run. Report it, then fix it as its own commit with a regression test.
4. Before the Slice C deploy: drain Temporal (no running `founder_sequence`), prove it with a list of open workflows, deploy, then start a fresh sequence.
5. Document changes (this file, steering files) go straight to `main`. Code goes through a PR.

## A. Slice A: review fields on drafts (MARKEYE-92, PR 22, merged 4adab14)

- [x] A1 Airtable `drafts` has review_status (pending, approved, changes_requested, rejected), review_note, reviewed_by, reviewed_at, review_round (checked through the schema API)
- [x] A2 Unit tests: 1261 passed
- [x] A3 Live round trip on the real base for every status, clear to empty, test draft deleted
- [x] A4 Approved status with `approved` unticked is refused by the model (Alex P1, fixed in 1bedaa3)
- [x] A5 Deployed to Render web and worker, both live, no startup errors
- [ ] A6 Send block for a rejected or changes requested draft proven on a real send attempt (unit tests only so far)

## B. Slice B: one Slack message per draft, Approve and Reject

- [x] B1 Each unsent draft that needs review gets its own Slack message (email, LinkedIn note, LinkedIn DM, X DM), showing channel, subject (email), body, gate result
- [x] B2 Approve ticks `approved` and sets review_status approved, reviewed_by, reviewed_at in Airtable, and wakes the sequence
- [x] B3 The Slack message is edited after the click: "Approved by <name> at <time>", buttons gone
- [x] B4 Reject opens a Slack form; an empty reason is refused
- [x] B5 Reject stores review_status rejected, the reason, reviewer and time; approved stays false; the message shows "Rejected"
- [ ] B6 A rejected draft is not sent, even if `approved` is ticked by hand in Airtable
- [ ] B7 Stale button: if the draft text changed after the message was posted, the click is refused with a clear note
- [ ] B8 A user not in SLACK_APPROVER_IDS gets 403 on Approve and on Reject
- [ ] B9 A button for a draft of another company is refused
- [ ] B10 A draft with no gate result, a sent draft, or a suppressed founder cannot be approved
- [x] B11 Pressing Approve twice changes nothing the second time
- [ ] B12 Only the operator's private channel receives draft text; logs and alerts hold ids only
- [x] B13 SLACK_BOT_TOKEN set on outreach-web (secret, set through the Render API, name checked against render.yaml: 0 missing)
- [x] B14 Deployed 834ba08 to Render web and worker, both live, /healthz 200, no startup errors (PR 23 merged)

## C. Slice C: Request changes

- [ ] C1 Request changes opens a form; an empty note is refused
- [ ] C2 The note is saved on the draft (review_status changes_requested, review_note, reviewer, time); nothing is approved
- [ ] C3 A revise signal reaches the waiting sequence; the sequence keeps waiting
- [ ] C4 Only that one draft is redrafted (the other channels of the founder are untouched), using the note as an instruction
- [ ] C5 The revised draft goes through the gate again and returns to Slack as a new message marked with its round
- [ ] C6 A note that asks for a term the offer or facts do not support (for example a trial) is rejected by the gate
- [ ] C7 After 3 rounds the draft goes to the human queue and no more redrafts are made
- [ ] C8 The redraft costs are logged against the company; no founder data in logs
- [ ] C9 Temporal drained and proven before the deploy (list of open workflows is empty), then a fresh sequence is started after it
- [ ] C10 Deployed to Render web and worker, both live, no startup errors

## D. Docs and records

- [ ] D1 `docs/render.md` section 9 updated: approval order no longer matters, Slack review flow, SLACK_BOT_TOKEN on the web service
- [ ] D2 Linear MARKEYE-92 comment per slice with the test result
- [ ] D3 `build-queue.md` marks MARKEYE-92 done

## E. End to end, from the start (Markeye, demo mode)

- [ ] E1 `outreach intake-manual` creates (or reuses) the Markeye company and founder; the stage flow runs through research, emails, brief, plan, draft, gate
- [ ] E2 Slack shows one message per draft; the full text is readable without opening Airtable
- [ ] E3 Request changes on one draft with a note: a revised draft returns as round 2
- [ ] E4 Reject one draft with a reason: Airtable shows rejected and the reason
- [ ] E5 Approve the email draft: Airtable shows approved, the sequence wakes
- [ ] E6 The email arrives in the operator's inbox with the `[SANDBOX]` markers and passes every guardrail
- [ ] E7 Reply `interested` from Gmail arrives through the AgentMail webhook and is recorded
- [ ] E8 No draft text appears in Render logs, Temporal history or Linear
- [ ] E9 Airtable, Slack and the workflow state agree at every step (no draft approved in one and pending in another)

## Findings

| # | Finding | Status |
|---|---|---|
| 1 | Alex P1 on PR 22: review status approved was accepted while `approved` was false | Fixed (commit 1bedaa3), test added, gate and redraft clear the review state first |
| 2 | Slice B needs SLACK_BOT_TOKEN on outreach-web (the Reject form is a Slack modal); earlier note said it was only for Slice C | Fixed: token set on Render before the deploy |
| 3 | PR 23, Macroscope High: a whitespace-only founder name broke the whole approval alert (IndexError) | Fixed (30250d0), test added |
| 4 | PR 23, Macroscope High: a concurrent Approve and Reject on one draft could overwrite each other | Fixed (30250d0): per-draft lock plus re-read before write, test with gather |
| 5 | PR 23, Macroscope High: Approve signals the company-wide sequence, which can pass over drafts not yet approved (older behavior, not new) | Not fixed in B; pinned by a test; per-draft approval or revisit loop to be decided in Slice C, which changes the workflow anyway |
| 6 | PR 23, Alex P2: Slack views HTTP client never closed; `_user_id` helper duplicated | Fixed (30250d0) |
| 7 | Live test 2026-10-25: every click does 2 to 4 sequential Airtable reads before it answers. Measured 1.8 s (open form), 3.2 s (reject submit), 4.8 s (approve). Slack allows 3 s, so it shows an error or does nothing visible, and the operator clicks again | Fixed (PR 24, 2e31060): retest 2026-10-25 answered every click in 1 to 308 ms |
| 8 | Reject form did not open on the first click: views.open ran after the reads, trigger id expired (expired_trigger_id at 3.4 s) | Fixed (PR 24): both forms opened on the first click |
| 9 | Reject submit stored the rejection (draft rejected, reason saved) but took 3.2 s, so Slack showed an error; two more submits were refused as already rejected | Fixed (PR 24): submits answered in 1 ms, rejection stored about 3 s later |
| 10 | Approve on one draft took 4.8 s: draft approved and the email sent, but Slack looked as if it failed | Fixed (PR 24): answered in 5 ms, approved and sent in the background |
| 11 | A successful click logs nothing, so 4 clicks on the first draft could not be traced afterward | Fixed (PR 24): every click logs review_click with outcome and duration |
| 12 | Operator request: after a reject there should be a way to give feedback that leads to a redraft | Fold into Slice C (Request changes) |
| 13 | Retest 2026-10-25: the operator saw no message change after a click; Slack edits were failing silently | Fixed (PR 26, 769a5ce): every edit is logged; retest showed Approved by and Rejected by in Slack, all edits ok |
| 14 | Operator asks: the Approve confirm text is unclear; the old company Approve sends alert is noise | Slice C: clearer confirm text, drop the old alert |
