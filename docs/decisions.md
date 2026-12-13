# Operator decisions

One dated line per decision, newest first. Quotes are the operator's own words. Linear and this file win over any chat summary (`.kiro/steering/memory.md`).

## 2026-10-29

- Work at a Startup list: the page blocks tools and needs a login, so the operator pasted it. "extract only the companies I provided ... include no additional information": new table `internship_startups` with company, batch, website, founder, LinkedIn and X (62 companies, 121 founder rows, public YC pages).
- Company profile and signals (funding type, what they do, hiring, funding, scaling, social, a short note for the email): "You can build this, but only for all 2027 batches ... for a test run". Tavily and Exa credits allowed; the operator offers other tools (Firecrawl, TinyFish, open-source scrapers) on request. Done for the 21 companies of the 2027 batches; LinkedIn posts not read (no scraping behind a login). Then "add this to the founders table": 11 read-only lookup columns on `founders`.
- Job outreach (operator's own GTM internship or junior role): target YC founders "that are hiring" and those "not hiring" (VC funded, "they will need intern or junior role persons"), "after this ... target agencies, like the GTM agencies". 3 groups (GTM role posted, hiring other roles, not hiring). Steps 1 and 2 (hiring and remote columns, read the YC jobs pages): operator said "yes"; done, nothing sent.
- Memory setup (MARKEYE-90): "apply #6 as well". Done with the memory MCP server, the steering rule, two hooks and this file.
- MARKEYE-80 (Temporal test hang): "fix #4", then "merge it". PR 34 merged as a77295c.
- MARKEYE-83: "merge done". PR 33 merged as a898b0a.
- MARKEYE-22 demo: research, offers, drafts and review wait for the operator: "please wait while I craft my offers ... just wait for further instructions".
- Repo visibility: "I have already made this repo public". MARKEYE-79 (history scan, remove real Plyxl founder lines) stays at the end.
- Review bots: "If Greptile is not answering, do not use it. Just use the existing ones that are answering, such as Alex". Earlier the same day: "don't use CodeRabbit right now; use Greptile instead".
- Jev gate (MARKEYE-88): "Use 60% for now. If needed, we can increase to 80% ... Create a switch for this". Switch `jev.gate_threshold` 0.6 or 0.8, set 0.6. Jev itself stays off.
- Emails: "extract the first 20 emails" from the Airtable founders view `2027`; the operator added some emails by hand.
- Airtable: add a batch column on founders ("Adding the batch in this way will help me track it"); remove the blank founder rows.
- YC list: load all batches from 2025 to 2027, "only active companies" (business Airtable plan). Founders' LinkedIn from the public YC pages ("i mean founders linkedin").
- Make the repo public: "lets do this on the end".
- README: rewrite in the freeCodeCamp structure, and "rewrite the about us, descriptions and the tags as well".

## Earlier (from the build queue and Linear)

- 2026-10-26: Attio CRM built early on the operator's order; stays off until `providers.crm: attio`.
- 2026-10-26: CodeRabbit replaces Greptile while Greptile's free credits are used up.
- 2026-10-25: document-only changes go straight to main; code goes through a branch and a PR.
- 2026-10-25: Slack draft review: one draft at a time, buttons Approve, Request changes, Reject.
- 2026-10-24: one environment in demo mode (every email goes only to the operator); the real offer, proof, sender, postal address and sending domain (MARKEYE-33) are deferred on purpose to the end.
- 2026-10-24: `runs.reason` is never written: error class only, ids only, no founder data in logs or alerts.
