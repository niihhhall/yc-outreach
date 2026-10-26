# Render: the pipeline worker (Phase 2)

One Render background worker runs `outreach worker --queue pipeline` (both workflows and the pipeline activities). It is defined in the Blueprint file `render.yaml` at the repo root. The social worker never runs on Render. The same Blueprint also defines the web service `outreach-web` (webhooks and dashboard): its steps are in [docs/web.md](web.md).

Prerequisites: a Temporal Cloud namespace and API key (`docs/temporal.md` sections 1 and 2). Pick a Temporal region near Render `singapore`.

## 1. Create the Blueprint

1. Render Dashboard > New > Blueprint.
2. Connect the GitHub repo `niihhhall/yc-outreach`, branch `main`. Render reads `render.yaml` and shows two services: `outreach-pipeline-worker` (background worker, plan `0.5c-512mb`, region `singapore`) and `outreach-web` (web service, see [docs/web.md](web.md)).
3. The region cannot be changed later.

What the Blueprint sets: native Python runtime (Python 3.12 from `.python-version`, uv `0.13.4` via `UV_VERSION`), build `uv sync --frozen --no-dev`, start `uv run --frozen --no-dev outreach worker --queue pipeline`, 1 instance, auto-deploy off, 150 s between SIGTERM and SIGKILL. No Dockerfile: the native runtime supports uv.

## 2. Secrets

Every secret in `render.yaml` is `sync: false`: the file has names only. Render asks for the values once, when the Blueprint is created.

- Required (the worker stops at start with `config error: missing environment variables: ...`, names only, if one is missing): `TEMPORAL_ADDRESS`, `TEMPORAL_NAMESPACE`, `TEMPORAL_API_KEY`, `AIRTABLE_TOKEN`, `AIRTABLE_BASE_ID`, `FIREWORKS_API_KEY` (or `CF_AIG_TOKEN` when `providers.llm` is `ai_gateway`), `REOON_API_KEY`, `AGENTMAIL_API_KEY`, `AGENTMAIL_INBOX`.
- Optional (stages degrade or a later phase uses them): every other name, for example `TAVILY_API_KEY`, `EXA_API_KEY`, finder keys, `SLACK_BOT_TOKEN`, `SLACK_APPROVAL_CHANNEL`. Without Slack the notifier writes to the log.

Later Blueprint syncs ignore `sync: false` entries. A secret added after creation must be set by hand: service > Environment > Add Environment Variable. Change values there too, never in `render.yaml`.

`WEBHOOK_SECRET` (the Context.dev monitor secret) moved to `outreach-web` with the other webhook secrets; the worker never read it. If it is still set on the worker from an earlier Blueprint, deleting it there is harmless.

## 3. Scale: one instance

Keep `numInstances: 1`. Do not scale up: the send lock is a file on the instance, so two workers could send at the same time.

## 4. First deploy and the schedule

1. Service > Manual Deploy > Deploy latest commit.
2. When the log shows `worker_started`, run once from a laptop with the same `TEMPORAL_*` env: `uv run outreach schedule apply`.

Smoke test (laptop, or the service Shell): `uv run outreach worker --check` prints `worker check ok: queue=pipeline namespace=...` and exits 0, or exits 1 (`worker check failed: <type>`) or 2 (missing env). Ctrl+C during the check exits 1 (`worker check interrupted`). It proves the env and that Temporal Cloud is reachable; a wrong API key may only fail when the worker starts polling.

## 5. Logs

Service > Logs: live tail, search, filter by instance. The worker writes one JSON line per event to stdout, never a key or a value from the env. Search for:

- `worker_started` (queue, namespace)
- `worker_stopping` with `"signal": "SIGTERM"`: the old instance during a deploy
- `worker_stopped`: shutdown finished, exit 0

At the first redeploy, check that the old instance logs `worker_stopping` with `SIGTERM`. This proves the signal reaches Python through `uv run` (expected, not yet confirmed on Render).

## 6. Deploy rules

- Auto-deploy is off. Deploy by hand (Manual Deploy), outside the 19:00 IST batch and outside the send window.
- A deploy starts the new instance first, then sends SIGTERM to the old one. For a short time two workers run. The old one stops polling at once and gets up to 120 s for running activities, then Render kills it at 150 s.

## 7. Roll back

Service > Deploys page > pick an earlier deploy > Rollback. Render reuses that deploy's build, start command, env vars and instance count. A dashboard rollback turns auto-deploy off (it is already off).

## 8. Limits

- The filesystem is ephemeral: `data/usage/` (vendor daily budgets), `.state/` and `.locks/` reset on every deploy. Email send caps are not affected (counted from Airtable rows). Reoon and Tavily daily budgets can be overspent after a same-day deploy. Tracked as a `discovered` Linear issue.
- Not verified yet: whether Render captures stderr as well as stdout (the worker logs to stdout); whether the Logs level filter reads the JSON `level` key; whether an empty value is accepted for a `sync: false` var at creation; how long old and new worker instances overlap during a deploy.

## Sources

- Blueprint spec (`type: worker`, `runtime`, `plan`, `autoDeployTrigger`, `numInstances`, `maxShutdownDelaySeconds`, `sync: false`): https://render.com/docs/blueprint-spec
- Plan names: https://render.com/docs/compute-plans-update
- Python version (`.python-version`, `UV_VERSION`): https://render.com/docs/python-version
- uv in the native Python runtime: https://render.com/changelog/added-uv-to-the-python-native-runtime
- Deploys, SIGTERM, ephemeral filesystem: https://render.com/docs/deploys
- Rollbacks: https://render.com/docs/rollbacks
- Logs: https://render.com/docs/logging
- Regions: https://render.com/docs/regions
- uv forwards SIGTERM to the child: https://github.com/astral-sh/uv/issues/12108

## 9. Demo mode on Render (the one-system setup)

Until go-live, both services run in demo mode: every email goes only to the sandbox address
(docs/sandbox.md section 10). The three switches are set on BOTH services through the Render API
or dashboard, never in `render.yaml`, and they are set when the service is created so no process
ever starts without them:

| Name | Value |
|---|---|
| `SANDBOX_EMAIL` | the operator's own address |
| `SANDBOX_ALLOW_CLOUD` | `true` (lets sandbox mode use Temporal Cloud) |
| `SANDBOX_LEDGER` | `false` (no undo ledger, data stays) |

Checks after every deploy, because "live" only means the process started:

1. Compare the env var NAMES on each service with `render.yaml`. Lines in the Blueprint can carry a
   trailing comment; a script that reads the names must allow for it, or a variable is silently
   skipped (this left `WEBHOOK_SECRET` and `FIREWORKS_API_KEY` unset on the first deploy).
2. The worker log shows `worker_started` on the Cloud namespace and the demo banner.
3. The web address answers `/healthz` 200, an unsigned webhook 401, the dashboard without a login
   401 and an oversized body 413.
4. Slack: Interactivity Request URL is `https://<web service>.onrender.com/webhooks/slack`
   (Socket Mode off). AgentMail: one webhook for the sending inbox pointing at
   `https://<web service>.onrender.com/webhooks/agentmail`, its secret in `AGENTMAIL_WEBHOOK_SECRET`.

Draft review happens in Slack (MARKEYE-92). The approval order no longer matters and the old
company Approve sends button is gone. Each unsent draft (email, LinkedIn note, LinkedIn DM, X DM)
gets its own message with three buttons:

- Approve: sets `approved` and `review_status=approved` on that draft, then wakes the workflow.
  The workflow re-reads each founder's drafts from the store, so approving one draft never passes
  over another. Before a send the worker runs the gate rules again on the approved text, so a hand
  edit in Airtable that adds an unsupported claim goes back to Slack for review instead of out.
- Request changes: a form with a required note. Only that draft is redrafted in a worker activity,
  gated again and posted as a new message marked with its change round. After 3 rounds it goes to
  the human queue: fix the text in Airtable, clear `review_status` (leave it empty), then tick
  `approved`, in that order.
- Reject: a form with a required reason. That draft is dropped; the founder is not suppressed. The
  rejected message offers Redraft with a note (same path and round limit as Request changes).

The web service needs `SLACK_BOT_TOKEN` (the forms are Slack modals). A change to
`founder_sequence` is not patched: drain Temporal first (no running `founder_sequence`), deploy web
and worker, then start fresh sequences.

Go-live is removing `SANDBOX_EMAIL`, `SANDBOX_ALLOW_CLOUD` and `SANDBOX_LEDGER` from both services
and redeploying.