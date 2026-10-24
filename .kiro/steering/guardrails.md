---
inclusion: always
---
# Guardrails (code must enforce; values in `config/guardrails.yaml`)

- No send without `approved = true` on the draft AND a passing guardrail check.
- Email: max 20 per sending domain per day; warmed custom domain only; never `@agentmail.to`.
- LinkedIn: max 15 invites/day; DM only after accept. X: max 10 DMs/day.
- Social actions: random 3-10 min gaps; operator's daytime only (Asia/Kolkata).
- Checkpoint (CAPTCHA, login prompt, unusual-activity page) → stop ALL social tasks, alert Slack, never retry.
- Reply "not interested" or "unsubscribe" → stop all contact with that founder forever.
- Social plugin: `SOCIAL_ENABLED=false` by default. Operator logs in by hand; code never handles passwords.
- Never commit secrets, real founder data, or replies. gitleaks runs in pre-commit and CI.
- Sandbox (`SANDBOX_EMAIL`, local only, docs/sandbox.md): every email goes to that one address (SandboxMailer, enforced at the mailer); only agentmail.to, the warmed-domain/DNS checks and the postal address are relaxed; every other rule still applies; every Store write is ledgered and undone by `outreach sandbox cleanup`; OFF with a non-empty ledger refuses to send; production (daily-batch Schedule, Render worker) is paused for the whole test because the Airtable base is shared.
