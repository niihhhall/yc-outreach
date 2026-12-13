# Design

## Stages (one action file each)
`intake → research → email_find → verify → brief → plan → draft → gate → [approve] → send → (P2) triage`
Contract: `run(record_id) -> StageResult{ok, data, cost, error}`; reads/writes via `Store`; sets `stage` on success.

## Adapters (src/outreach/adapters)
| Protocol | P1 service | Fallback |
|---|---|---|
| LLM | Fireworks direct (P2: Cloudflare AI Gateway) | `llm.fallback_model` (GLM) on outage / model not found |
| CompanyDirectory | yc-oss daily JSON (cached) | YC page |
| CompanyPageReader | public YC page `data-page` JSON |: |
| Researcher | Tavily extract/search | Exa fetch |
| EmailFinder | pattern + GetProspect (manual CSV) | Exa agent_run |
| Verifier | Reoon | MillionVerifier (Activepieces webhook) |
| Mailer | AgentMail |: |
| Store | Airtable | Postgres (later) |
| Notifier | Slack | stdout |
| Gate (P2, `providers.gate: jev`) | rules first, then Jev (one Noul call, judged by the `jev.gate_threshold` switch: 0.6 or 0.8, docs/jev.md) | `gate_result=unchecked` (human queue) on error, timeout, missing key or low p |
| Reply triage (P2, `providers.replies: jev`) | keyword rules first, then Jev Choice | rules class on Jev failure; `human` below `jev.reply_min_confidence`; a rules opt-out always wins (docs/jev.md) |

## Data (Airtable)
Five tables, created by hand; field names are exact (snake_case). `id` = Airtable record id, not a field. First field listed = primary field. Single-select options must match exactly (no `typecast`, so a wrong option fails with 422). Child tables keep a link field (for the UI) **and** a text id field (for queries; formulas cannot match linked ids). Datetimes are UTC.
- companies: **name**, yc_url, website, batch, summary, brief, founder_count, stage, cost_usd, hiring (checkbox, yc-oss isHiring), remote (single select: Fully remote, Remote, Partly remote, Not remote), open_jobs, gtm_jobs, intern_jobs (numbers, from the company's YC jobs page), gtm_roles (long text: title, type, location, visa; no people), jobs_url, jobs_checked_at (operator job-outreach labels, written by `.agents/tasks/hiring_label.py`, never read by the pipeline), what_they_do, email_note (long text, from sourced facts only), funding (long text: YC standard deal, or a later round with its source), funding_source (url), team_size (number), launched_at (date), newest_job_days (number), signals (long text: hiring, scaling, funding, launch, news), profile_sources (long text: URLs used), profile_checked_at (operator job-outreach profile, written by `.agents/tasks/company_profile.py`, never read by the pipeline), facts (long text: JSON list of ≤8 `{id f1..f8, kind, text, source_url}`; written by research, cited by brief/draft), gift_url (optional: work done for this company)
- founders: **name**, company→companies, company_id, title, linkedin_url, x_handle, email, email_source(published|pattern|finder|guess), email_status(valid|invalid|catch_all|unknown), confidence(confirmed|high|medium|low), pitch_rank, stage, offer, proof, gift_url (optional per-founder overrides), hiring, remote, gtm_jobs, intern_jobs, what_they_do, email_note, funding, signals, team_size, newest_job_days, launched_at, gtm_roles, jobs_url, funding_source, open_jobs (lookups of the same companies fields, read only), batch (lookup of companies.batch through the company link: read only, for the operator's views; the code never reads or writes it)
- drafts: **key** (`founder_id:channel`), founder→founders, founder_id, channel(email|li_note|li_dm|x_dm), subject, body (footer-free), gate_result(pass|human|unchecked), gate_notes (long text: failed gate checks), copy_source (which offer/proof/gift was used, e.g. `offer:role:ceo proof:none gift:company`), approved(bool), sent_at, sent_from, message_id, send_key (text: `record_id:send`, written before the mailer is called), send_attempt_at (date/time: claim time; set with sent_at empty = unresolved, never sent again until the operator checks the AgentMail sent folder and sets sent_at or clears it)
- events: **key** (`founder_id:type:at`), founder→founders, founder_id, type(reply|bounce|accept|checkpoint|error), class, payload_ref, sent_message_id (text: our outbound message id the event belongs to, empty when matched by sender only), at (the inbox message time when known)
- internship_startups (operator job outreach, not read by the pipeline): **company**, batch, website, founder, linkedin_url, x_url. One row per active founder of the startups the operator pasted from Work at a Startup (Internship; eng, sales, marketing), founders from the public YC pages. Written by `.agents/tasks/waas_list.py`.
- suppressions: **key** (first non-null hash, else founder_id), email_sha256, linkedin_sha256, x_sha256, founder_id, reason(unsubscribe|not_interested|bounce|manual), at
- `stage` options (companies + founders): intake, research, email_find, verify, brief, plan, draft, gate, send, triage. Company carries intake/research/brief/plan; founder carries email_find/verify/draft/gate/send.

## Compliance
- Every email = footer-free `drafts.body` + footer from `guardrails.yaml` `compliance` (unsubscribe line + sender postal address), built by `compose_email_body`; the mailer sends exactly that and sets `List-Unsubscribe: <mailto:sender?subject=unsubscribe>` (CAN-SPAM). `can_send_email` blocks a missing or placeholder footer.
- Suppressions apply to every channel (email, LinkedIn, X) and are checked before any contact. They store pseudonymized identifiers (unsalted sha256 of the normalized email / LinkedIn URL / X handle): still personal data, minimized: retained indefinitely to honour opt-out. P1 writer: `outreach suppress`; P2: reply-triage.
- `data.retention_days` (default 90): founder personal data older than this is deleted; suppressions are exempt. Enforcement job comes later.

## Phase 2 workflows (Temporal)
Code: `src/outreach/workflows/` (deterministic; imports only stdlib, temporalio and `contract.py`), `src/outreach/workers/` (activities, client, schedule, worker). Ops: `docs/temporal.md`.
- `daily_batch` (Schedule `daily-batch`, `sequence.schedule_time` 19:00 in `guardrails.timezone`, overlap skip; made by `outreach schedule apply`): activity `select_batch` returns the intake candidates in store order (at most 1000), the quota `sequence.companies_per_day` and the sequence settings; the batch starts candidates until the quota is met, and a refused start (sequence already ran, for example failed at research and still at intake) does not use a slot → starts child `founder_sequence` per company, id `founder-sequence-<company_id>`, REJECT_DUPLICATE (a second start for the same company is refused, counted `already_started`) + ABANDON (children outlive the batch).
- `founder_sequence(company_id)`: activities research → email_find → verify → brief → plan → draft → gate on queue `pipeline` (email_find runs the waterfall, which finds and verifies in one pass; verify is a read-only check that every founder reached stage verify; plan returns founder ids in pitch order) → alert `approval_needed` → wait signal `approve` (in addition to `drafts.approved`, never instead) → for each founder in pitch order: hold while paused → `send_email` (Sender.run for that founder: every send guardrail still decides) → `social_step` on queue `social` only when `SOCIAL_ENABLED` (stub until T20) → wait `sequence.founder_gap_days` (ends early on stop). A transient block (`company_already_emailed_today`, `domain_cap`) retries the same founder after the gap, at most 3 times. A send store/mailer error fails the run with an alert (never a retry loop).
- Signal `reply(class)`: classes in `stop_contact_on_reply` (not_interested, unsubscribe) → stop all; `pause_on_reply` (not_now) → pause `sequence.not_now_pause_days` (30); interested, referral → stop + alert; other classes ignored. Query `state` returns status, stage, founders, sends, blocks, pause and stop reason (ids only).
- Config-driven values (social flag, reply classes, gap and pause days) come from an activity or the workflow input, so they are in history; the workflow never reads env or files.
- Queues: `pipeline` (Render worker: `outreach worker --queue pipeline`), `social` (InstaBox, opt-in).
- Activity defaults: start_to_close 120s, retry max 3, backoff 2.0, non-retryable: AuthError, GuardrailError, CheckpointError. Our exceptions map to ApplicationError with type = class name (`workers/errors.py`); idempotency key `record_id:stage` stays the source of truth inside activities.

## Web (P2, FastAPI on Render)
Code: `src/outreach/web/` (app factory `create_app`, one router per route), started by `outreach web` (Render service `outreach-web`, ops: `docs/web.md`). Refuses to start (ConfigError, names only) without `AGENTMAIL_WEBHOOK_SECRET`, `SLACK_SIGNING_SECRET`, `SLACK_APPROVER_IDS`, `WEBHOOK_SECRET`, `DASHBOARD_USER`, `DASHBOARD_PASSWORD`, `TEMPORAL_*`, `AGENTMAIL_*` (and Airtable env for `store: airtable`).
- Every webhook: body size limit (413 before reading), signature on the raw bytes with `hmac.compare_digest` and a 5 minute window (401 `{"ok": false}`, no detail), signal with a short timeout; a failed signal or store call answers 503 so the sender retries.
- `POST /webhooks/agentmail` (Svix: `svix-id`, `svix-timestamp`, `svix-signature`): `message.received` → `Tracker.ingest` (same P1 reply rules as `sync-replies`; opt-outs suppress every identity before any signal) → signal `reply(class)` (every class except `auto_reply`); `message.bounced` → founder invalid + suppression `bounce`, only when the bounced address is the owner of our cited message (no signal: Sender refuses suppressed founders). Dedupe: payload `event_id` in `.state/` (per instance, reset on deploy) plus the durable `events.payload_ref`. Webhook lookups are targeted Store calls `find_draft_by_message_id` and `find_founders_by_email`; a stranger's opt-out that only names a founder in its text is left to `sync-replies` (kept as the daily backstop).
- `POST /webhooks/slack` (v0 HMAC over `v0:{ts}:{body}`): the approval alert carries an `Approve sends` button (`approve_sequence`); a click by a member id in `SLACK_APPROVER_IDS` sends `approve` (403 otherwise). Still in addition to `drafts.approved`, never instead.
- `POST /webhooks/contextdev` (`X-Context-Signature: t=..,v1=..` with `WEBHOOK_SECRET`): dedupe on `X-Context-Id`, records `{id, event, at}` in state `contextdev_events`; no signal until T19.
- `GET /dashboard` (HTTP Basic, constant-time, no defaults): unsent drafts + drafts sent today (guardrails tz) per company with gate result; emails masked (`a***@example.com`), no bodies or reply text, every value HTML-escaped, strict CSP. `GET /healthz` open, returns only `{"ok": true}`.

## Errors
Final failure → Slack `#pipeline-errors` + `events` row. LLM parse fail → retry once → human queue.

## Copy (offer, proof, gift)
Per founder, first found wins: founder field > company field (gift only) > `config/playbook.yaml` role entry (gtm, ceo, president_coo, cto, other) > `settings.copy` > none. Missing gift: permission call to action. Missing proof: no result line and no extra numbers. Missing offer: founder not drafted. Values are never invented or left as placeholders. The gate only accepts numbers from that founder's own offer and proof.
