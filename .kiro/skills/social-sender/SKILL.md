---
name: social-sender
description: Opt-in LinkedIn/X sending from the operator's logged-in browser on InstaBox. Use only in plugins/social/ and only when SOCIAL_ENABLED=true.
---
Worker on queue `social`; Playwright attaches to the persistent, already-logged-in profile. Code never types passwords.
Activities: `li_invite(url, note?)`, `li_dm(url, text)`, `x_dm(handle, text)`.
Before each action: read `guardrails.yaml` (daily cap, active hours) → random 3–10 min wait.
Each action: open page → check for checkpoint (CAPTCHA, login, unusual activity; Jev Noul in P2) → act with fixed selectors → screenshot to log.
Checkpoint → raise `CheckpointError` (non-retryable) → signal all workflows to stop social → Slack alert.
Selector not found → fail that action, alert; do not loop.
Warn in README: platform terms restrict automation; default off.
