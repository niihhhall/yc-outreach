# Temporal (Phase 2)

`daily_batch` runs every day at 19:00 Asia/Kolkata and starts one `founder_sequence` per company: pipeline stages, operator approval, then one founder a day. Every send still goes through `Sender` and its guardrails; Temporal only adds timing.

## 1. Namespace on Temporal Cloud

1. Temporal Cloud > Namespaces > Create Namespace. Pick a region near the worker (Render), set retention (for example 30 days), choose API key authentication.
2. The namespace page shows the gRPC endpoint `<namespace>.<account>.tmprl.cloud:7233` and the full name `<namespace>.<account>`.

## 2. API key

1. Temporal Cloud > Settings > API Keys > Create API Key (or create a service account and an API key for it, preferred for the Render worker).
2. Give that user or service account Write permission on the namespace (Namespaces > your namespace > Permissions).
3. Copy the key once. Store it only in `.env` locally and in the Render environment. It is never logged or printed by the code.

## 3. Environment

| Name | Value |
|---|---|
| `TEMPORAL_ADDRESS` | `<namespace>.<account>.tmprl.cloud:7233` |
| `TEMPORAL_NAMESPACE` | `<namespace>.<account>` |
| `TEMPORAL_API_KEY` | the API key (connects with TLS) |
| `SOCIAL_ENABLED` | `false` (default). `true` adds the `social` step, which is a stub until T20 |

Plus every Phase 1 key the stages need (Airtable, Fireworks or AI Gateway, Reoon, AgentMail, Slack). Missing `TEMPORAL_*` variables stop `worker` and `schedule apply` with exit code 2 and the missing names.

Sequence settings live in `config/settings.yaml` under `sequence:` (`companies_per_day` 5, max 20, ramped in T21; `founder_gap_days` 1; `not_now_pause_days` 30; `schedule_time` "19:00"). The time zone is `guardrails.timezone`.

## 4. Run the worker

```
uv run outreach worker --queue pipeline   # workflows + pipeline activities (on Render: docs/render.md)
uv run outreach worker --queue social     # only on the InstaBox, only with SOCIAL_ENABLED=true (T20)
```

Deploying the `pipeline` worker on Render (Blueprint, secrets, logs, rollback): [docs/render.md](render.md). The worker checks its env at start (missing names, exit 2), logs JSON to stdout, and on SIGTERM stops polling and gives running activities 120 s to finish.

Run one `pipeline` worker: the send lock is a file in the worker's working directory. If another send holds it, the workflow waits 10 minutes and tries again (up to 6 times).

## 5. Apply the schedule

```
uv run outreach schedule apply
```

Creates the Schedule `daily-batch` (or updates it in place when it exists): workflow `daily_batch`, queue `pipeline`, every day at `sequence.schedule_time` in `guardrails.timezone`, overlap skip. Nothing is created at import or worker start.

## 6. Signals and query

Until the webhooks land (T17), send signals with the Temporal CLI or the Cloud UI:

```
temporal workflow signal --workflow-id founder-sequence-<company_id> --name approve
temporal workflow signal --workflow-id founder-sequence-<company_id> --name reply --input '"not_now"'
temporal workflow query  --workflow-id founder-sequence-<company_id> --type state
```

Tick `approved` on the drafts in Airtable first: `approve` only lets the sequence start sending, the drafts still need `approved = true` and a passing guardrail check.

| Reply class | Effect |
|---|---|
| `not_interested`, `unsubscribe` | stop all contact (suppression is still written by sync-replies / reply-triage) |
| `not_now` | pause 30 days; a later `not_now` extends the pause |
| `interested`, `referral` | stop and alert the operator (a human takes over) |
| anything else | recorded, ignored |

Ids: `founder-sequence-<company_id>` with reuse policy REJECT_DUPLICATE, so a company is sequenced once per retention window (a second batch start is counted as `already_started` and does not use a slot of the daily quota; the batch moves on to the next intake company). A company whose sequence failed stays at intake and is skipped by later batches; the `stage_failed` alert is the cue to fix it and restart it by hand. To run a company again, start `founder_sequence` by hand with a new workflow id. Children are ABANDONed, so they keep running after the batch finishes.

## 7. Tests

```
uv run pytest -m temporal          # workflow tests on the time-skipping test server
uv run pytest -m "not temporal"    # everything else
```

The first run downloads the test server (about 60 MB) into `~/.cache/temporal-test-server` (override with `TEMPORAL_TEST_SERVER_DIR`). Offline, point `TEMPORAL_TEST_SERVER_PATH` at an existing binary; without either the workflow tests skip with the reason. CI caches the binary (`actions/cache`, keyed on `uv.lock`) and sets `TEMPORAL_TESTS_REQUIRED=1`, so a missing server fails the build instead of skipping.
