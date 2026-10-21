---
name: yc-intake
description: Turn pasted YC company URLs or a screenshot into company records. Use at stage intake or when the operator pastes companies.
---
In: URLs and/or image. Out: `[{name, yc_url, website}]` → `companies` (stage=intake).
1. Image → role `brain-vision`, prompt: "List every company name and YC link as JSON." URLs → parse.
2. Normalize `yc_url` to `https://www.ycombinator.com/companies/<slug>`.
3. Missing website → read it from the YC page in stage research; leave null here.
4. Dedupe on `yc_url`. Never invent a company the input does not show.
Test: fixture screenshot/URL list → exact JSON.
