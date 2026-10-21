---
name: email-waterfall
description: Find and verify a founder email with source and confidence. Use at stages 4–5.
---
Order (stop at first hit): published (LinkedIn about, site, YC page) → pattern → finder (GetProspect CSV) → Exa agent_run ($0.02).
- pattern allowed only if ≥1 published address on the domain uses it (e.g. `firstname@`). Name from legal first name (Mitchell, not Mitch) unless a source shows otherwise.
Verify: Reoon (power) → on unknown: MillionVerifier webhook.
Confidence:
| source | verifier | confidence |
|---|---|---|
| published | any non-invalid | confirmed |
| pattern | catch_all | high |
| finder | catch_all | medium |
| guess | any | low |
| any | invalid | drop |
Respect daily limits in `settings.limits`. Never send to `low`; flag for LinkedIn first.
Test: plyxl.com → catch_all; aarush@ = confirmed; nirmay@ = high.
