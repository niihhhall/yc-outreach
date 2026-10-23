---
name: yc-intake
description: Turn pasted YC company URLs or a screenshot into company records. Use at stage intake or when the operator pastes companies.
---
Code: `src/outreach/actions/intake.py` · CLI: `outreach intake --input urls.txt [--image shot.png]`.
In: URLs and/or image. Out: `[{name, yc_url, website, batch}]` → `companies` (stage=intake).
1. Image → role `brain-vision`, prompt: "List every company name and YC link as JSON." URLs → parse (`#` comments, blank lines ignored).
2. Normalize `yc_url` to `https://www.ycombinator.com/companies/<slug>`.
3. Resolve each slug: yc-oss directory (https://github.com/yc-oss/api, cached daily in `data/yc-oss/`) → name, website, batch. Not in yc-oss (new/unlaunched) or yc-oss down → public YC page. Neither → `not_found`.
4. Screenshot names without a link resolve only on a single exact directory match; otherwise `unresolved`.
5. Dedupe on `yc_url` (input and store). Never invent a company the input does not show.
Test: `tests/unit/test_intake.py` (fakes) · fixtures: `tests/fixtures/yc_oss_plyxl.json` (real, company-only), `yc_page_example.html` (synthetic).
Pasted rows: `outreach run` picks up Airtable rows with a `yc_url` and no `stage` (the "To process" view), fills that same row in place, and leaves bad, non-YC or duplicate rows untouched (reported, never deleted).
