# Web service: webhooks and dashboard (Phase 2)

`outreach web` runs a small FastAPI app (`src/outreach/web/`). On Render it is the second service of the Blueprint `render.yaml`, `outreach-web` (plan `starter`, region `singapore`, one instance, health check `/healthz`). It does four things:

| Route | Auth | What it does |
|---|---|---|
| `POST /webhooks/agentmail` | Svix signature (`AGENTMAIL_WEBHOOK_SECRET`) | A reply: same rules as `sync-replies`, opt-outs suppressed on every channel, then the `reply(class)` signal to `founder-sequence-<company_id>` (none for `auto_reply`). A bounce: founder marked invalid and suppressed. |
| `POST /webhooks/slack` | Slack signing secret + `SLACK_APPROVER_IDS` | The `Approve sends` button on the approval alert sends the `approve` signal, then the 200 is sent and only after it the alert is edited to `Approved by @user at <time>` (button removed) through the click's `response_url` as a background task, so a slow Slack never delays the 3 second answer; the edit is best-effort and only for `hooks.slack.com/actions` addresses. Drafts still need `approved` in Airtable. |
| `POST /webhooks/contextdev` | HMAC with `WEBHOOK_SECRET` | Records the event id and name for T19. Nothing else yet. |
| `GET /dashboard` | HTTP Basic (`DASHBOARD_USER`, `DASHBOARD_PASSWORD`) | Read-only list of unsent drafts and drafts sent today, per company, with the gate result. Emails masked, no bodies, no reply text. |
| `GET /healthz` | none | `{"ok": true}` and nothing else. |

Signatures are checked on the raw body in constant time, with a 5 minute replay window. A bad signature gets `401 {"ok": false}` and no detail.

## 1. Secrets

Set them on `outreach-web` (Render asks at Blueprint creation; later: service > Environment). The service refuses to start, with `config error: ...` naming the variables (never values), when one is missing or malformed.

| Name | Where it comes from |
|---|---|
| `AGENTMAIL_WEBHOOK_SECRET` | AgentMail console > Webhooks > your endpoint > signing secret (starts `whsec_`). |
| `SLACK_SIGNING_SECRET` | Slack app settings > Basic Information > App Credentials > Signing Secret. |
| `SLACK_APPROVER_IDS` | Comma list of Slack member ids allowed to approve: your Slack profile > three dots > Copy member ID (`U...`). |
| `WEBHOOK_SECRET` | The secret you give the Context.dev monitor webhook (16+ characters). |
| `DASHBOARD_USER`, `DASHBOARD_PASSWORD` | Your choice. The password needs 16+ characters, for example `python -c "import secrets; print(secrets.token_urlsafe(24))"`. There is no default. |
| `TEMPORAL_ADDRESS`, `TEMPORAL_NAMESPACE`, `TEMPORAL_API_KEY` | Same values as the worker (`docs/temporal.md`). |
| `AIRTABLE_TOKEN`, `AIRTABLE_BASE_ID`, `AGENTMAIL_API_KEY`, `AGENTMAIL_INBOX` | Same values as the worker. |

## 2. Register the webhook URLs

Replace `<host>` with the service URL from Render (for example `outreach-web.onrender.com`).

1. AgentMail console > Webhooks > Create: URL `https://<host>/webhooks/agentmail`, event types `message.received` and `message.bounced`, scoped to the sending inbox. Copy the signing secret into `AGENTMAIL_WEBHOOK_SECRET`.
2. Slack app settings > Interactivity & Shortcuts > On, Request URL `https://<host>/webhooks/slack`. The bot already has `chat:write` for the approval alert; no new scope is needed.
3. Context.dev monitor: webhook URL `https://<host>/webhooks/contextdev`, secret = `WEBHOOK_SECRET`.

## 3. Test with curl

```bash
curl https://<host>/healthz                                   # {"ok":true}
curl -i https://<host>/dashboard                              # 401 with WWW-Authenticate: Basic
curl -u "$DASHBOARD_USER" https://<host>/dashboard            # curl prompts for the password
curl -i -X POST https://<host>/webhooks/agentmail -d '{}'     # 401: unsigned
```

A signed Slack request, with the secret read from the environment (never typed into the shell history). It uses a button for a company id that has no running sequence, so the answer is `200 {"ok":true}` and the log shows `sequence_not_found`; your member id must be in `SLACK_APPROVER_IDS`, else `403`:

```bash
export SLACK_MEMBER_ID=U0123ABCD   # your own member id
python - <<'EOF' > /tmp/slack.sh
import hashlib, hmac, json, os, time, urllib.parse
ts = str(int(time.time()))
payload = {"type": "block_actions", "user": {"id": os.environ["SLACK_MEMBER_ID"]},
           "actions": [{"action_id": "approve_sequence", "value": "recTEST0000000000"}]}
body = urllib.parse.urlencode({"payload": json.dumps(payload)})
sig = "v0=" + hmac.new(os.environ["SLACK_SIGNING_SECRET"].encode(),
                       f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
print(f"curl -i -X POST https://<host>/webhooks/slack -H 'X-Slack-Request-Timestamp: {ts}' "
      f"-H 'X-Slack-Signature: {sig}' --data-raw '{body}'")
EOF
sh /tmp/slack.sh && rm /tmp/slack.sh
```

AgentMail's console can send a test event to the endpoint; an unknown event type is answered `200` and ignored.

## 4. Behaviour on failure

- A failed Temporal signal (timeout 5 s, 2.5 s for Slack) or a failed Airtable call answers `503`: AgentMail and Context.dev retry the delivery. Slack does not retry: press the button again (`approve` is idempotent).
- Opt-outs are applied first: the suppression rows (email, LinkedIn, X) are written before the signal is tried, so an opt-out holds even when the signal fails. The retry re-checks the suppression and re-sends the signal without a second event row.
- A sequence that does not exist or already finished (Temporal NOT_FOUND) is logged as `sequence_not_found` and answered `200`.
- Body limits: AgentMail 256 KiB, Slack and Context.dev 64 KiB (`413`).

## 5. Dedupe and the backstop

- AgentMail events are deduped by the payload `event_id` (org and inbox level webhooks deliver the same event with different `svix-id`s), Context.dev by `X-Context-Id`. The fast layer lives in `.state/` on the instance and is reset on every deploy; the durable layer is `events.payload_ref` in Airtable, so a redelivery after a deploy never records twice.
- Keep running `uv run outreach sync-replies` once a day. The webhook only looks at the drafts and founders a message points at; a stranger's opt-out that only names a founder in its text, or a bounce notice that cites our id only in its text, is caught by `sync-replies`.

## 6. Logs

One JSON line per event on stdout with `company_id` and `workflow_id` where known, never a secret, a header, a body, an email address or reply text. Search for: `webhook_rejected` (bad signature), `webhook_triaged` (kind and reply class), `signal_sent`, `signal_failed`, `sequence_not_found`, `slack_approve_click` (`approver_allowed` true/false), `contextdev_event`, `dashboard_unauthorized`, `request` (method, route, status, duration).

## Sources

- AgentMail webhook verification (Svix headers, dedupe on `event_id`): https://docs.agentmail.to/webhook-verification
- Svix manual verification: https://docs.svix.com/receiving/verifying-payloads/how-manual
- AgentMail events: https://docs.agentmail.to/api-reference/webhooks/events/message-received
- Slack request signing: https://docs.slack.dev/authentication/verifying-requests-from-slack
- Context.dev webhooks: https://branddev.mintlify.app/webhooks
- Render web services and health checks: https://render.com/docs/blueprint-spec
