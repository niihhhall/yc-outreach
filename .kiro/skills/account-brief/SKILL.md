---
name: account-brief
description: Write the 1-sentence summary, 5-line brief and pitch order for a company. Use at stages brief and plan.
---
Use only `facts[]` from company-research (cite fact ids). Role `brain-fast`.
Summary: ≤25 words, "<Company> <does what> for <whom>."
Brief, 1 line each: ICP · GTM motion · stage (batch, team size) · signal (hiring, launch, funding; or "none found") · hook (the one fact the email opens with).
Pitch order: GTM owner → CEO → President/COO → CTO → others; tie → the one with a published email first. Store `founder_count`, `pitch_rank`.
No adjectives without a fact. Unknown → "unknown", never a guess.
Code: `src/outreach/actions/brief.py`, pitch rules `src/outreach/domain/pitch.py` · CLI: `outreach brief [--company-id ID]`. Lines citing missing fact ids become "unknown" (signal: "none found"); an unknown hook falls back to the first product fact. Stored: `companies.summary`, `companies.brief` (5 lines `Label: text [f1, f3]`), `founder_count`, `founders.pitch_rank`.
