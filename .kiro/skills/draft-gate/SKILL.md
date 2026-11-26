---
name: draft-gate
description: Check drafts before the operator sees them. Use at stage gate.
---
Checks (P1 rules in code; P2 Jev Noul questions in ONE call):
1. Contains ≥1 company-specific fact from the brief.
2. Exactly one CTA.
3. Within channel cap (caps apply to the body only, not the compliance footer).
4. No placeholder (`PLACEHOLDER_PATTERNS` in `guardrails.py`: `{{`, `[link]`, `[number]`, `TBD`).
5. No claim absent from facts or `settings.copy`.
6. Email: the composed email (`compose_email_body`: body + footer) contains the unsubscribe line and the sender postal address from `guardrails.yaml` `compliance` (CAN-SPAM). The mailer also sets the `List-Unsubscribe` header.
Fail → rewrite once with the failed checks listed → re-check → still fail → `gate_result=human`.
Jev error/timeout → `gate_result=unchecked` (human queue). Jev switch `jev.gate_threshold`: 0.6 (current) or 0.8 (strict); placeholder and claims are asked as "is something wrong" (docs/jev.md, MARKEYE-88).
At send time `can_send_email` re-checks 4 and 6 on every draft, whatever the gate result.
Code: `src/outreach/domain/gate.py` (rules), `src/outreach/actions/gate.py` · CLI: `outreach gate --company-id ID [--regate]`. Extra P1 checks: CTA must be the last line, no em/en dash, no number absent from facts or copy, banned phrases (flattery, filler, market claims). Placeholder-only failures are not rewritten. Failed codes go to `drafts.gate_notes`. The gate never sets `approved`.
