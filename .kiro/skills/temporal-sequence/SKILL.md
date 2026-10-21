---
name: temporal-sequence
description: Build the Phase 2 Temporal workflows for the multi-founder sequence. Use with temporal-developer when writing workflows/, workers/.
---
Workflows: `daily_batch` (Schedule 19:00 Asia/Kolkata) → child `founder_sequence(company_id)` per company.
`founder_sequence`:
1. activities: research → email_find → verify → brief → plan → draft → gate (queue `pipeline`).
2. `await workflow.wait_condition(approved)` — signal `approve` (from Slack webhook).
3. for founder in pitch order: activity send_email; if social enabled → activity on queue `social`; `await workflow.sleep(timedelta(days=1))`; check `stopped`.
4. signal `reply(class)`: not_interested|unsubscribe → stop all; not_now → pause 30 days; interested|referral → stop + alert.
Rules: no I/O, clock or random in workflow code; activity retry max 3, start_to_close 120s; non-retryable AuthError, GuardrailError, CheckpointError; idempotency key `record_id:stage`.
Test: time-skipping test env; one test per signal path.
