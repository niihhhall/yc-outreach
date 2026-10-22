# Tasks

## Phase 1 — demo (6 companies)
- [x] 1 Scaffold repo layout, MIT LICENSE, `.env.example`, `CONTEXT.md`, `config/*.yaml` · skill: code-structure
- [x] 2 CI: ruff, mypy, pytest (not live), gitleaks; pre-commit gitleaks · skill: security-preflight
- [x] 3 Domain models (pydantic) + Store adapter + Airtable service (4 tables) · R13 · skill: test-driven-development
- [x] 4 LLM adapter (OpenAI-compatible, role → model from settings) · skill: code-structure
- [x] 5 Fixtures: real yc-oss Plyxl record (company-only) + synthetic YC page (Example Co, 4 active + 1 inactive founder); live check on real Plyxl page · skill: test-driven-development
- [x] 6 Action intake · R1 · skill: yc-intake
- [x] 7 Action research · R2 · skill: company-research
- [ ] 8 Actions email_find + verify · R3 R4 · skill: email-waterfall
- [ ] 9 Actions brief + plan · R5 R6 · skill: account-brief
- [ ] 10 Action draft · R7 · skill: outreach-copy
- [ ] 11 Action gate (rules only, no Jev) · R8 · skill: draft-gate
- [ ] 12 CLI `run | status | send --approved`; Slack approval message · R9 R10 · skill: code-review-and-quality
- [ ] 13 Run on 6 companies; review; send approved emails; log results · skill: crystallize

## Phase 2 — production (20/day)
- [ ] 14 AI Gateway routes + budget; switch LLM base URL
- [ ] 15 Temporal: namespace, `founder_sequence`, `daily_batch`, Schedule · R11 R13 · skill: temporal-developer
- [ ] 16 Render worker (`pipeline` queue) wrapping actions as activities · skill: temporal-developer
- [ ] 17 FastAPI webhooks + dashboard; secrets verified · R14
- [ ] 18 Jev gate + reply triage · R8 R11 · skills: draft-gate, reply-triage
- [ ] 19 Context.dev monitors → priority
- [ ] 20 Social plugin on InstaBox (opt-in) · R12 · skills: social-sender, evidence-driven-testing
- [ ] 21 Ramp 5 → 10 → 20/day; weekly cost row
