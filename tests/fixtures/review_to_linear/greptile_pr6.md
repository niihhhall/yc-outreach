<!-- greptile_summary -->

<h2><a href="https://app.greptile.com/api/retrigger?id=85965482"><picture><source media="(prefers-color-scheme: dark)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/RetriggerDark.svg?v=2"><source media="(prefers-color-scheme: light)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/Retrigger.svg?v=2"><img alt="Retrigger" src="https://greptile-static-assets.s3.amazonaws.com/badges/Retrigger.svg?v=2" align="right"></picture></a><a href="https://app.greptile.com/markeye/github/niihhhall/yc-outreach/-/pull/6"><picture><source media="(prefers-color-scheme: dark)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/ViewInGreptileDark.svg?v=2"><source media="(prefers-color-scheme: light)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/ViewInGreptile.svg?v=2"><img alt="View in Greptile" src="https://greptile-static-assets.s3.amazonaws.com/badges/ViewInGreptile.svg?v=2" align="right"></picture></a>Confidence Score: 0/5</h2>

**[High impact]** The changes reach operators\, stored outreach records\, and founders who may receive email\.

The PR needs fixes before merging because pasted intake can stop runs, unfinished work can be skipped, emails can send twice, and reply sync can wrongly allow or block contact.

<h2>Findings</h2>

1. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Pasted URLs match themselves** <a href="https://github.com/niihhhall/yc-outreach/pull/6#discussion_r4348565534">▶</a>
2. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Unfinished stages get skipped** <a href="https://github.com/niihhhall/yc-outreach/pull/6#discussion_r4348565544">▶</a>
3. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Failed drafts never retry** <a href="https://github.com/niihhhall/yc-outreach/pull/6#discussion_r4348565552">▶</a>
4. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Memory stages cannot share work** <a href="https://github.com/niihhhall/yc-outreach/pull/6#discussion_r4348565567">▶</a>
5. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Drafts can send twice** <a href="https://github.com/niihhhall/yc-outreach/pull/6#discussion_r4348565575">▶</a>
6. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;<img alt="Security" src="https://greptile-static-assets.s3.amazonaws.com/badges/Security.svg?v=2" align="top">&nbsp;**Forged bounces disable prospects** <a href="https://github.com/niihhhall/yc-outreach/pull/6#discussion_r4348565597">▶</a>
7. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Failed opt\-outs never retry** <a href="https://github.com/niihhhall/yc-outreach/pull/6#discussion_r4348565606">▶</a>
8. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Replies trigger the wrong decision** <a href="https://github.com/niihhhall/yc-outreach/pull/6#discussion_r4348565615">▶</a>
9. <img alt="P2" src="https://greptile-static-assets.s3.amazonaws.com/badges/p2.svg?v=9" align="top">&nbsp;**Send preview overstates the queue** <a href="https://github.com/niihhhall/yc-outreach/pull/6#discussion_r4348565585">▶</a>

<h3>Summary</h3>

Adds the combined `outreach run` command and in-place intake of pasted Airtable rows.
- One run takes YC links through company research and planning.
- Approved drafts can be sent through a checked sending domain.
- Replies and bounces update outreach records and future contact.
- Operators can check company progress and send an approval summary.

<details open><summary><h3>Diagram</h3></summary>

```mermaid
%%{init: {'theme': 'neutral'}}%%
flowchart TD
  A[File URLs] --> C[Intake]
  B[Pasted Airtable rows] --> C
  C --> D[Research]
  D --> E[Find and verify emails]
  E --> F[Brief and plan]
  F --> G{Draft requested?}
  G -->|Yes| H[Draft and gate]
  H --> I[Operator approval]
  I --> J[Separate send command]
  J --> K[AgentMail]
  K --> L[Reply sync]
  L --> M[Events and suppressions]
```
</details>

<!-- greptile_confidence_score:0 -->

<sub>Reviews (1) · Last reviewed commit: ["outreach run: every stage in order, Airt..."](https://github.com/niihhhall/yc-outreach/commit/fe15a9f423926ae47828d518ece2f4654d82bdd5) · [Reviewed by Greptile](https://www.greptile.com/?utm_source=greptile_review&utm_medium=github&utm_campaign=review_private)</sub>