<!-- greptile_summary -->

<h2><a href="https://app.greptile.com/api/retrigger?id=85928433"><picture><source media="(prefers-color-scheme: dark)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/RetriggerDark.svg?v=2"><source media="(prefers-color-scheme: light)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/Retrigger.svg?v=2"><img alt="Retrigger" src="https://greptile-static-assets.s3.amazonaws.com/badges/Retrigger.svg?v=2" align="right"></picture></a><a href="https://app.greptile.com/markeye/github/niihhhall/yc-outreach/-/pull/3"><picture><source media="(prefers-color-scheme: dark)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/ViewInGreptileDark.svg?v=2"><source media="(prefers-color-scheme: light)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/ViewInGreptile.svg?v=2"><img alt="View in Greptile" src="https://greptile-static-assets.s3.amazonaws.com/badges/ViewInGreptile.svg?v=2" align="right"></picture></a>Confidence Score: 1/5</h2>

**[Medium impact]** The PR changes a bounded founder\-outreach workflow\, from draft creation through operator review\.

Fix the gate's incorrect pass and failure cases, premature stage advancement, and false prior-contact claims before merging.

<h2>Findings</h2>

1. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Valid gift links fail** <a href="https://github.com/niihhhall/yc-outreach/pull/3#discussion_r4347832023">▶</a>
2. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Missing facts pass** <a href="https://github.com/niihhhall/yc-outreach/pull/3#discussion_r4347832031">▶</a>
3. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Drafts invent earlier contact** <a href="https://github.com/niihhhall/yc-outreach/pull/3#discussion_r4347832036">▶</a>
4. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Empty gate skips drafting** <a href="https://github.com/niihhhall/yc-outreach/pull/3#discussion_r4347832041">▶</a>
5. <img alt="P2" src="https://greptile-static-assets.s3.amazonaws.com/badges/p2.svg?v=9" align="top">&nbsp;**Fallback briefs keep dashes** <a href="https://github.com/niihhhall/yc-outreach/pull/3#discussion_r4347832046">▶</a>
6. <img alt="P2" src="https://greptile-static-assets.s3.amazonaws.com/badges/p2.svg?v=9" align="top">&nbsp;**Repairs lack approved copy** <a href="https://github.com/niihhhall/yc-outreach/pull/3#discussion_r4347832051">▶</a>

<h3>Summary</h3>

Adds company-scoped drafting and a rules gate:
- Each founder gets outreach drafts for the channels they can use.
- The gate checks each unsent draft and records what still needs a person.
- Generated text and email checks now follow a no-dash rule.
- Project notes and test lint settings are updated alongside the new workflow.

Fix the gate's URL counting, empty-fact matching, premature stage advancement, and unsupported prior-contact claims before merging. Also complete brief cleanup and supply approved copy to the repair prompt.

<details open><summary><h3>Diagram</h3></summary>

```mermaid
%%{init: {'theme': 'neutral'}}%%
flowchart TD
  A[Company brief and facts] --> B[Draft messages per founder]
  B --> C[Clean dashes and save unapproved drafts]
  C --> D[Check draft rules]
  D -->|Pass| E[Save pass, approval false]
  D -->|Only placeholders fail| F[Save human with reasons]
  D -->|Other failures| G[Rewrite once]
  G --> H[Clean dashes and recheck]
  H -->|Pass| E
  H -->|Fail| F
  E --> I[Write local review file]
  F --> I
  I --> J[Operator reviews and approves separately]
```
</details>

<!-- greptile_confidence_score:1 -->

<sub>Reviews (1) · Last reviewed commit: ["T11: gate rewrite keeps the trial and ea..."](https://github.com/niihhhall/yc-outreach/commit/d4bc330e8a957a9fa21f12ebd300a3c508a14e4e) · [Reviewed by Greptile](https://www.greptile.com/?utm_source=greptile_review&utm_medium=github&utm_campaign=review_private)</sub>