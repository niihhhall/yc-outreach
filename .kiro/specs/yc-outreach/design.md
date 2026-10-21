# Design

## Stages (one action file each)
`intake → research → email_find → verify → brief → plan → draft → gate → [approve] → send → (P2) triage`
Contract: `run(record_id) -> StageResult{ok, data, cost, error}`; reads/writes via `Store`; sets `stage` on success.

## Adapters (src/outreach/adapters)
| Protocol | P1 service | Fallback |
|---|---|---|
| LLM | Fireworks direct (P2: Cloudflare AI Gateway) | route fallback |
| Researcher | Tavily extract/search | Exa fetch |
| EmailFinder | pattern + GetProspect (manual CSV) | Exa agent_run |
| Verifier | Reoon | MillionVerifier (Activepieces webhook) |
| Mailer | AgentMail | — |
| Store | Airtable | Postgres (later) |
| Notifier | Slack | stdout |
| Gate (P2) | Jev | human queue |

## Data (Airtable)
- companies: id, name, yc_url, website, batch, summary, brief, founder_count, stage, cost_usd
- founders: id, company→, name, title, linkedin_url, x_handle, email, email_source, email_status, confidence, pitch_rank, stage
- drafts: id, founder→, channel(email|li_note|li_dm|x_dm), body, gate_result, approved(bool), sent_at, message_id
- events: id, founder→, type(reply|bounce|accept|checkpoint), class, payload_ref, at

## Phase 2 workflows (Temporal)
- `daily_batch` (Schedule, 19:00 Asia/Kolkata): picks N companies → starts `founder_sequence` per company.
- `founder_sequence(company_id)`: activities stages 1–9 → wait signal `approve` → for each founder by pitch_rank: send email (queue `pipeline`), enqueue social (queue `social`) → timer 1 day → next founder; signal `reply` → stop/pause per class.
- Queues: `pipeline` (Render worker), `social` (InstaBox, opt-in).
- Activity defaults: start_to_close 120s, retry max 3, backoff 2.0, non-retryable: AuthError, GuardrailError, CheckpointError.

## Web (P2, FastAPI on Render)
`POST /webhooks/agentmail|contextdev|slack` → verify secret → Temporal signal. `GET /dashboard` → today's drafts.

## Errors
Final failure → Slack `#pipeline-errors` + `events` row. LLM parse fail → retry once → human queue.
