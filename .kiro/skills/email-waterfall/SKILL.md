---
name: email-waterfall
description: Find and verify a founder email with source and confidence. Use at stages email_find and verify.
---
Evidence per company (cheapest first, stop when found): company pages via Tavily extract → Bright Data Web Unlocker (bot-blocked sites, mailto: in HTML) → web search "@domain": Tavily search → Exa → Bright Data SERP. LinkedIn/X/Facebook/Instagram/Google pages are never used.
Order per founder (stop at first non-invalid): published (address on the company's own site) → pattern → finder (address on a third-party public page, then GetProspect CSV).
- published = public sources only (company site, YC page, public posts); no logged-in LinkedIn.
- pattern allowed only if ≥1 published address on the domain uses it (e.g. `firstname@`). Name from legal first name (Mitchell, not Mitch) unless a source shows otherwise.
- Hits on third-party pages (press, blogs, directories) count as `finder`. A failing or out-of-credit source is a note, never a failure.
Verify: Reoon (power) → on unknown: MillionVerifier webhook. Verifier skipped (daily limit hit) = `unknown`.
Confidence:
| source | verifier | confidence |
|---|---|---|
| published | valid / catch_all / unknown | confirmed |
| pattern | valid | high |
| pattern | catch_all | high |
| finder | valid | medium |
| finder | catch_all | medium |
| pattern / finder | unknown | low |
| guess | any non-invalid | low |
| any | invalid | drop |
Catch-all is never `confirmed` unless `source = published`.
No evidence → no email (no `guess` is generated, so no verifier credits are spent on guesses). email_find + verify run as one step; the founder's stage jumps to `verify`. Operator-typed emails are verified, never replaced.
Code: `src/outreach/actions/email_waterfall.py`, rules in `src/outreach/domain/email.py` · CLI: `outreach emails [--company-id ID]` · finder CSV: `inputs/getprospect.csv` (git-ignored) · Exa step: not built yet.
Respect daily limits in `settings.limits` (tracked in `data/usage/`). Never send to `low` (enforced by `can_send_email`); flag for LinkedIn first.
Test: plyxl.com → catch_all; aarush@ = confirmed; nirmay@ = high.
