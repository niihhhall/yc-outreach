# Sandbox mode: test the full flow without emailing a real person

Set `SANDBOX_EMAIL` and the whole pipeline (CLI, Temporal worker, web service) runs as usual,
but every email goes to that one inbox, and every record it creates or changes in Airtable is
written to a ledger so `outreach sandbox cleanup` can undo it. Code: `src/outreach/sandbox/`.

## What sandbox does

| Area | In sandbox |
|---|---|
| Recipient | `SandboxMailer` replaces `to` with `SANDBOX_EMAIL` on every send. cc, bcc or a recipient header (To, Cc, Bcc, Reply-To, From, Sender, Return-Path) for any other address raises `GuardrailError` before anything is sent. The AgentMail client itself is also locked to that address. There is no code path to the raw mailer. |
| Markers | Subject starts with `[SANDBOX] `. The first body line names the intended founder (record id and name, never the founder email). Slack posts start with `[SANDBOX]`. |
| Sender | An AgentMail `agentmail.to` inbox is allowed (refused when sandbox is off). The warmed domain and SPF/DMARC/DKIM checks are skipped. The footer uses `compliance.sandbox_postal_address` (default "Sandbox test, not a real send"). |
| Every other guardrail | Unchanged: approval, gate result, placeholders, dashes, confidence, invalid address, suppression (real opt-outs still block), 20 per domain per day, one founder per company per day, durable send claim, run lock, fresh re-verify, re-read before send. |
| Airtable | Same base as production. Every create and update goes through a recording store and is appended to `.state/sandbox-ledger.json` (table, record id, and for updates only the changed fields with their previous values). Rows pasted by hand into `companies` are ignored. |
| Temporal | Local dev server only: a non-local `TEMPORAL_ADDRESS` is refused, so sandbox workflows never run on Temporal Cloud. This does NOT protect the shared Airtable base: the production worker reads it too, so production must be paused for the whole test (step 0). |
| Social | Off (LinkedIn and X never run). |
| Startup | CLI commands print a `SANDBOX MODE` banner on stderr. Worker and web service log `sandbox: true`. |

With `SANDBOX_EMAIL` unset everything behaves as before, with one addition: `outreach send`
(and the worker's send) refuses while the ledger still has entries, so a draft approved during
the sandbox is never sent to the real founder. Run the cleanup first.

## 0. Pause production first (mandatory)

The sandbox writes to the production Airtable base. The production `daily_batch` Schedule
(Temporal Cloud, 19:00 Asia/Kolkata) starts a sequence for every company at stage `intake`
in that base, and the production worker (Render, no `SANDBOX_EMAIL`) runs it with the real
mailer: a sandbox company still at `intake` would get unledgered writes, a Slack approval
without `[SANDBOX]` and, on Approve, a real email to the real founder. So, before step 1:

1. Pause the Schedule on Temporal Cloud: Cloud UI > Schedules > `daily-batch` > Pause, or
   `temporal schedule toggle --schedule-id daily-batch --pause --reason "sandbox test"` with
   the production `--address`, `--namespace` and `--api-key`.
2. Suspend the Render pipeline worker: Render dashboard > the worker service > Suspend. No
   production workflow runs while it is suspended.
3. Check both: the Schedule shows Paused, the worker shows Suspended.

Keep both stopped for the whole test. Resume them only after step 9 ends with exit code 0,
`outreach sandbox status` shows `ledger: 0 entries` and every `still approved` draft is
unticked: Render > Resume, then
`temporal schedule toggle --schedule-id daily-batch --unpause` (or Unpause in the Cloud UI).

## 1. Environment

Use a separate local `.env`. (`SANDBOX_EMAIL` on Render is only for the one-system demo mode in section 10, never next to a production worker.)

| Name | Value |
|---|---|
| `SANDBOX_EMAIL` | `founder@markeye.space` (one plain address, not the sending inbox) |
| `AGENTMAIL_API_KEY` | AgentMail console > API keys |
| `AGENTMAIL_INBOX` | the test inbox, for example `<name>@agentmail.to` |
| `AGENTMAIL_WEBHOOK_SECRET` | the `whsec_` secret of the webhook in step 2 |
| `AIRTABLE_TOKEN`, `AIRTABLE_BASE_ID` | the production base (operator decision) |
| `FIREWORKS_API_KEY` (or `CF_AIG_TOKEN`), `REOON_API_KEY`, `TAVILY_API_KEY` | as in production |
| `SLACK_BOT_TOKEN`, `SLACK_APPROVAL_CHANNEL`, `SLACK_SIGNING_SECRET`, `SLACK_APPROVER_IDS` | step 5 |
| `TEMPORAL_ADDRESS` | `localhost:7233` |
| `TEMPORAL_NAMESPACE` | `default` (the default for a local address) |
| `TEMPORAL_API_KEY` | leave empty: a local address uses no key and no TLS |
| `DASHBOARD_USER`, `DASHBOARD_PASSWORD`, `WEBHOOK_SECRET` | any values (password and secret 16+ characters) |

`config/guardrails.yaml` needs no change: the placeholder postal address and the empty
`warmed_domains` only matter when sandbox is off.

Check it: `uv run outreach sandbox status` prints `sandbox: ON`, the target inbox and
`ledger: 0 entries`.

## 2. AgentMail inbox

1. AgentMail console > Inboxes > Create inbox, for example `outreach-test@agentmail.to`. Put it in `AGENTMAIL_INBOX`.
2. Console > API keys > Create; put it in `AGENTMAIL_API_KEY`.
3. After step 4 (you have the tunnel URL): Webhooks > Create, URL `https://<tunnel>/webhooks/agentmail`, events `message.received` and `message.bounced`, scoped to the test inbox. Copy the signing secret into `AGENTMAIL_WEBHOOK_SECRET` and restart the web service.

## 3. Local Temporal

```bash
temporal server start-dev          # gRPC on localhost:7233, UI on http://localhost:8233, namespace default
```

## 4. Worker, web service and tunnel

Three terminals, all in the repo with the sandbox `.env`:

```bash
uv run outreach worker --queue pipeline    # logs worker_started ... "sandbox": true
uv run outreach web --port 10000           # logs web_started ... "sandbox": true
cloudflared tunnel --url http://localhost:10000   # or: ngrok http 10000
```

Use the `https://...` URL the tunnel prints as `<tunnel>` below. It changes on every restart
of a free tunnel: update the AgentMail webhook and the Slack request URL when it does.

## 5. Slack app

1. api.slack.com/apps > Create New App > From scratch, pick the workspace.
2. OAuth & Permissions > Bot Token Scopes: `chat:write`. Install to workspace, copy the Bot User OAuth Token into `SLACK_BOT_TOKEN`.
3. Basic Information > App Credentials > Signing Secret into `SLACK_SIGNING_SECRET`.
4. Interactivity & Shortcuts > On, Request URL `https://<tunnel>/webhooks/slack`.
5. Your member id (profile > three dots > Copy member ID) into `SLACK_APPROVER_IDS`.
6. Create a test channel, `/invite @<app>`, put the channel id in `SLACK_APPROVAL_CHANNEL`.

## 6. One company, CLI path

```bash
echo "https://www.ycombinator.com/companies/<slug>" > urls.txt
uv run outreach sandbox status
uv run outreach run --input urls.txt --draft      # intake, research, emails, brief, draft, gate
uv run outreach status
```

In Airtable > drafts, review the email drafts of that company and tick `approved` on one.
Then:

```bash
uv run outreach send --approved --dry-run         # "warning: sandbox: every message goes to the sandbox inbox"
uv run outreach send --approved                   # one email, to SANDBOX_EMAIL only
```

Check `founder@markeye.space`: subject `[SANDBOX] ...`, first line `SANDBOX: intended for
founder record rec... (Name)`, footer "Sandbox test, not a real send".

## 7. Reply test

Answer that email from `founder@markeye.space` with Reply (keep the thread: a new mail does
not carry `In-Reply-To` and stays unmatched). Try `interested`, then on another run
`unsubscribe`.

```bash
uv run outreach sync-replies                       # or let the AgentMail webhook do it
```

An `interested` reply posts `[SANDBOX] ...` in Slack. An `unsubscribe` reply suppresses the
real founder record (that is the point of the test): the cleanup removes exactly that
suppression and restores the founder fields.

## 8. Temporal path

Start the sequence for the one company (its record id from `outreach status` or Airtable),
not the daily batch (that would pick every intake company of the shared base):

```bash
temporal workflow start --task-queue pipeline --type founder_sequence \
  --workflow-id founder-sequence-<company_id> --input '{"company_id": "<company_id>"}'
```

The workflow runs the stages, then Slack shows `[SANDBOX] [approval_needed] ...` with an
Approve sends button. Tick `approved` on a draft in Airtable, click the button, and the worker
sends one email to the sandbox inbox. Reply as in step 7; the AgentMail webhook sends the
`reply` signal. Watch it at http://localhost:8233. The next founder waits
`sequence.founder_gap_days`: cancel the workflow there when done
(`temporal workflow cancel --workflow-id founder-sequence-<company_id>`).

## 9. Cleanup

Stop the worker and the web service first (no new writes), then:

```bash
uv run outreach sandbox cleanup --dry-run         # what it would do, changes nothing
uv run outreach sandbox cleanup
```

It works newest first:

- records the sandbox created (companies, founders, drafts, events, suppressions) are deleted;
- fields it changed on existing records (for example founder `stage`, `email_status`, draft `sent_at`, `message_id`, `send_key`) are put back, only when they still hold the value the sandbox wrote;
- one line per action (`delete suppressions rec... reason=unsubscribe founder=rec...`, `restore founders rec... stage: send -> gate`), then `founder rec... still suppressed: no` for every founder it touched, then a summary.

`warning: draft rec... is still approved, untick it in Airtable before sandbox is turned off`
means a draft that existed before the sandbox was sent by the sandbox and is still ticked
(the tick was yours, so cleanup leaves it). Untick it now: once the ledger is clean, a
production send would email that founder.

Expect `still suppressed: no` for the founder you replied as. `yes` means a suppression the
sandbox did not create (a real opt-out): it is never removed. Finally `outreach sandbox
status` shows `ledger: 0 entries`; remove `SANDBOX_EMAIL` from the local `.env`, then resume
production (step 0).

Exit code 1 means a conflict or an error; the entry stays in the ledger:

- `conflict ... changed since the sandbox: stage`: the field was edited after the sandbox (by you or another run). Nothing of that entry is restored. Set the right value in Airtable by hand, then delete that entry from `.state/sandbox-ledger.json` (the `before` values show what it was).
- `error ... VendorError`: Airtable was unreachable; run cleanup again (it is idempotent).
- `error ... unresolved create in <table> since <time>`: a create was interrupted (crash, Ctrl+C) or failed after it may have reached Airtable, so its record id is unknown. A suppression is found again automatically (same founder, reason and time) and deleted; this error means no such row was found, or the table is not `suppressions`. Look in Airtable for a row in that table created at that time, delete it by hand if the sandbox made it, then delete that entry (`"op": "pending_create"`) from `.state/sandbox-ledger.json`.

## Limits

- Fields edited by hand in Airtable (for example ticking `approved`) are not in the ledger and are not undone. Untick them yourself; cleanup lists every pre-existing draft it un-sent that is still approved.
- Creates are write-ahead: the ledger gets an unfinished entry before Airtable is called, so a crash or Ctrl+C never leaves a record the ledger does not know about. Such an entry keeps the ledger not clean (sends with sandbox off stay refused) until cleanup resolves it.
- Production must stay paused (step 0) for the whole test: the sandbox cannot stop the production worker from reading the shared base.
- The ledger lock is an operating system lock on `.state/sandbox-ledger.lock`: a writer waits up to 300 seconds, and the lock is released when its holder exits or crashes. The file itself stays on disk; that is normal.
- One founder per company per day still applies in sandbox; the next founder of the same company waits until the next local day.

## 10. One deployed system in demo mode (Render + Temporal Cloud)

Sections 0 to 9 are the isolated, undoable test on a laptop. This section is the other way to
use the same switch: ONE system (one Airtable base, one Temporal Cloud namespace, one Render
worker, one Render web service) that runs in demo mode until go-live. Every email still goes
only to `SANDBOX_EMAIL`; the data is kept and nothing is undone.

Set these on BOTH Render services (and on any local process that talks to the same namespace):

| Name | Value | Why |
|---|---|---|
| `SANDBOX_EMAIL` | your own address | every email goes only here (SandboxMailer, `[SANDBOX]` subject and Slack prefix, social off) |
| `SANDBOX_ALLOW_CLOUD` | `true` | lets sandbox mode use Temporal Cloud. Say it only when EVERY worker and web process of the namespace has `SANDBOX_EMAIL` set; one process without it could send a real email |
| `SANDBOX_LEDGER` | `false` | no undo ledger: data stays, rows pasted in Airtable are read. The ledger lives in a file and Render's disk is wiped on every deploy |

Go-live is one change: remove `SANDBOX_EMAIL` (and the two switches) from both services and
redeploy. Until then:

- Test an opt-out only on your own record. A reply `unsubscribe` suppresses that founder record
  for good, and nothing undoes it in this mode.
- Do not load the YC list while demo mode is the only protection you want to rely on for a
  reply test; load it when you are ready to go live.
- `SOCIAL_ENABLED` stays `false` (sandbox forces it off, and the Blueprint sets it).

### Adding your own company (no YC page)

```bash
uv run outreach intake-manual --company "Your Co" --website https://yourco.example \
  --name "Your Name" --role "Founder/CEO" --email you@example.com
```

It creates the company at stage `intake` (batch `manual`) and the founder ready at `verify`. Research
then reads the company's own website only and never the YC page; with no readable website it fails
and writes no facts. Run it again with another `--name` to add a second founder. Rows pasted in
Airtable with a YC URL are read as usual (`SANDBOX_LEDGER=false`); a row without a YC URL needs this
command. The address is not printed, and `send` still re-verifies it before any email.
