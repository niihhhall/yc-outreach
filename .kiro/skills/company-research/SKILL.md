---
name: company-research
description: Extract founders and company facts from a YC page and website. Use at stage research.
---
In: company record. Out: founders `[{name, title, linkedin_url, x_handle}]` + `facts[]` (each with source URL).
1. Founders: `CompanyPageReader.read(yc_url)` parses the public YC page's embedded `data-page` JSON (no LLM). Active founders only; title as written ("Founder/COO"); LinkedIn/X from the page, normalized; missing → null (no guessing).
2. Company facts from yc-oss (one_liner, long_description, tags, batch, team_size, is_hiring; cite the yc-oss API URL) and the YC page.
3. Website facts: Researcher.extract([website, website/about]) — one Tavily call, basic depth; extraction via `brain-cheap` → pydantic `Facts`.
4. Facts: product line, ICP signals, GTM motion (e.g. founder build calls), pricing model, batch. Max 8, each with URL.
5. Store: founders (stage=research; suppressed people skipped; re-runs dedupe by LinkedIn/name) and `companies.facts` (JSON, ids f1..f8; YC facts first, max 3). Website facts citing a page we did not fetch are dropped. Missing Tavily key, used-up budget (`settings.limits.tavily_credits`, tracked in `data/usage/`) or a dead site → notes, not failure.`nCode: `src/outreach/actions/research.py` · CLI: `outreach research [--company-id ID]`.
Test: synthetic fixture `tests/fixtures/yc_page_example.html` → 4 active founders + 1 inactive; live check: real Plyxl page still parses (4 founders, titles Founder/CEO, Founder/COO, Founder/COO + President, Founder/CTO as of 2026-10-22).
