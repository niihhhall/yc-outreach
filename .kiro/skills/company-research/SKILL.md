---
name: company-research
description: Extract founders and company facts from a YC page and website. Use at stage research.
---
In: company record. Out: founders `[{name, title, linkedin_url, x_handle}]` + `facts[]` (each with source URL).
1. Researcher.extract([yc_url, website, website/about]) — one Tavily call, basic depth.
2. Founders = YC page "Active Founders" only; title as written ("Founder/COO").
3. LinkedIn/X links from the YC page; missing → null (no guessing).
4. Facts: product line, ICP signals, GTM motion (e.g. founder build calls), pricing model, batch. Max 8, each with URL.
5. Extraction via `brain-cheap` → pydantic `Founders`, `Facts`.
Test: Plyxl fixture → 4 founders, Aarush = "Founder & Head GTM".
