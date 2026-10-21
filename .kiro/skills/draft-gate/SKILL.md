---
name: draft-gate
description: Check drafts before the operator sees them. Use at stage 9.
---
Checks (P1 rules in code; P2 Jev Noul questions in ONE call):
1. Contains ≥1 company-specific fact from the brief.
2. Exactly one CTA.
3. Within channel cap.
4. No placeholder (`{{`, `[link]`, `[number]`, `TBD`).
5. No claim absent from facts or `settings.copy`.
Fail → rewrite once with the failed checks listed → re-check → still fail → `gate_result=human`.
Jev error/timeout → `gate_result=unchecked` (human queue). Jev threshold: pass if p≥0.8 (tune on first 30 labelled drafts).
