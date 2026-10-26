# Troubleshooting: failure alerts and their fixes

A failed stage or a stopped send posts one message to the Slack failure channel (`SLACK_ERROR_CHANNEL`; without it, the approval channel). The message has the step, the error class, one fix line per known class and a link to the Temporal run. It carries ids only: never founder names, emails or message text. Crashes the pipeline does not handle go to Sentry (`SENTRY_DSN`, worker and web), scrubbed the same way.

Code: `src/outreach/domain/failures.py` (the fix lines below are the same text), `src/outreach/workers/activities.py` (`alert_operator`), `src/outreach/services/sentry.py`.

## Reading an alert

```
[stage_failed] company recXXXX | draft failed for recYYYY (VendorError)
Fix (VendorError): a vendor call failed after retries ...
Guide: docs/troubleshooting.md
Temporal: https://cloud.temporal.io/namespaces/<namespace>/workflows/founder-sequence-recXXXX
```

1. Open the Temporal link: the failed activity shows the full error and every retry.
2. Find the class below and apply the fix.
3. Start a fresh sequence for the company (`.agents/tasks/seq.py start <company_id>` or `outreach run`). Finished stages are skipped, so only the failed one runs again.

## Error classes

| Class | What it means | Fix |
|---|---|---|
| `AuthError` | A vendor refused the key (401 or 403). Never retried. | Check the key on Render, rotate it if needed, redeploy, then start a fresh sequence. |
| `ConfigError` | A setting or env name is missing or wrong. | Run `outreach check-config` locally and compare the Render env names with `render.yaml`. |
| `VendorError` | A vendor call failed after retries (429, 5xx, timeout). | Check the vendor status page and daily quota (`data/usage/`), then start a fresh sequence. |
| `LLMParseError` | The model answer did not parse twice. | The item is in the human queue. Retry later, or fix the draft by hand in Airtable. |
| `GuardrailError` | A guardrail blocked the action (cap, suppression, domain). | Read the reason codes. It is working as designed unless a code is wrong. |
| `CheckpointError` | LinkedIn or X showed a security page. All social tasks stop. | Log in by hand, clear the page, never retry automatically. |
| `LockHeldError` | Another send run holds the lock. | Wait for it. If no run is active, remove the stale lock file on the worker. |
| `StateError` | A local state file could not be read or written. | Check the worker disk and restart the worker. |
| `NotFoundError` | A record is missing in Airtable (deleted or renamed). | Check the company and founder rows, then start a fresh sequence. |
| `StageFailed` | A pipeline stage failed after its retries. | Open the Temporal link for the cause, fix it, then start a fresh sequence. |
| `SendStopped` | The send stage stopped. | Read the blocked reason codes, fix the cause (approval, gate, caps, sender), start a fresh sequence. |
| `ReviewPostFailed` | A revised draft was saved but not posted to Slack. | Check `SLACK_BOT_TOKEN` and the channel, then press Retry redraft. |
| `TimeoutError` | A step ran past its time limit. | Check the vendor and worker logs at that time, then start a fresh sequence. |

## Known causes seen so far (sandbox and demo runs)

| Symptom | Cause | Fix |
|---|---|---|
| `nothing_to_send` after Approve | Old flow: Slack Approve before the Airtable tick | Gone since MARKEYE-92: review in Slack only |
| Env var unset after a deploy although it is in `render.yaml` | A script read the Blueprint names and missed lines with a trailing comment | Compare names by hand after every deploy (docs/render.md section 9) |
| Every draft write fails | Airtable `drafts` table missing a review column | Add the column named in the error (review_status, review_note, reviewed_by, reviewed_at, review_round) |
| Slack click shows an error or nothing | The click took more than 3 s, or a message edit failed | Fixed in PR 24 and 26; search the web log for `review_click`, `review_message_edited` and `slack_update_failed` |
| Reply never recorded | Reply sent from `markeye.space` (no DKIM), hidden by AgentMail | Reply from Gmail until MARKEYE-33 |
| Brief stage fails once with "summary missing a cited fact" | The model wrote a summary without a fact id | The retry usually passes; tracked in MARKEYE-88 |
| `sequence_not_found` in the web log | A click or reply arrived after the sequence finished | Expected; the click or reply is still saved |
| `config_warning ... no email can be sent` | Postal address or warmed domains not set yet | Expected in demo mode; set at go-live (MARKEYE-33) |

## Sentry

- Project `yc-outreach`; `SENTRY_DSN` on both Render services. Empty means Sentry is off.
- Environment `demo` while `SANDBOX_EMAIL` is set, `production` after go-live. Release is the Render commit.
- Never sent: request bodies, headers, query strings, local variables, breadcrumbs and log records. Any email address left in a message is masked as `[email]`.
- `SENTRY_AUTH_TOKEN` is for reading issues from the operator's laptop only. It is never set on Render.
