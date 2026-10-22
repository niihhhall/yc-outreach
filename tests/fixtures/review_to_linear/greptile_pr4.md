<!-- greptile_summary -->

<h2><a href="https://app.greptile.com/api/retrigger?id=85957437"><picture><source media="(prefers-color-scheme: dark)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/RetriggerDark.svg?v=2"><source media="(prefers-color-scheme: light)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/Retrigger.svg?v=2"><img alt="Retrigger" src="https://greptile-static-assets.s3.amazonaws.com/badges/Retrigger.svg?v=2" align="right"></picture></a><a href="https://app.greptile.com/markeye/github/niihhhall/yc-outreach/-/pull/4"><picture><source media="(prefers-color-scheme: dark)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/ViewInGreptileDark.svg?v=2"><source media="(prefers-color-scheme: light)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/ViewInGreptile.svg?v=2"><img alt="View in Greptile" src="https://greptile-static-assets.s3.amazonaws.com/badges/ViewInGreptile.svg?v=2" align="right"></picture></a>Confidence Score: 2/5</h2>

**[Medium impact]** The changes reach the bounded outreach workflow and its external contacts\.

Fix duplicate sends after failed runs, skipped address checks, and midnight limit checks before merging.

<h2>Findings</h2>

1. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Failed runs can resend emails** <a href="https://github.com/niihhhall/yc-outreach/pull/4#discussion_r4348379535">▶</a>
2. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Fresh address checks become optional** <a href="https://github.com/niihhhall/yc-outreach/pull/4#discussion_r4348379546">▶</a>
3. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Midnight bypasses daily limits** <a href="https://github.com/niihhhall/yc-outreach/pull/4#discussion_r4348379556">▶</a>
4. <img alt="P2" src="https://greptile-static-assets.s3.amazonaws.com/badges/p2.svg?v=9" align="top">&nbsp;**Preview ignores batch limits** <a href="https://github.com/niihhhall/yc-outreach/pull/4#discussion_r4348379565">▶</a>
5. <img alt="P2" src="https://greptile-static-assets.s3.amazonaws.com/badges/p2.svg?v=9" align="top">&nbsp;**Status counts blocked addresses** <a href="https://github.com/niihhhall/yc-outreach/pull/4#discussion_r4348379582">▶</a>
6. <img alt="P2" src="https://greptile-static-assets.s3.amazonaws.com/badges/p2.svg?v=9" align="top">&nbsp;**Approval messages count finished drafts** <a href="https://github.com/niihhhall/yc-outreach/pull/4#discussion_r4348379591">▶</a>

<h3>Summary</h3>

Adds approved email sending, domain checks, address rechecks, company status, and approval notifications.
- Approved drafts can now be sent after the sender checks them.
- Company status now shows where drafts stand.
- Approval reminders now go to Slack or the terminal.

<details open><summary><h3>Diagram</h3></summary>

```mermaid
%%{init: {'theme': 'neutral'}}%%
flowchart TD
  A[Approved unsent email drafts] --> B[Check sending domain]
  B --> C[Check approval and guardrails]
  C --> D{Dry run?}
  D -->|Yes| E[Report preview]
  D -->|No| F[Recheck address when configured]
  F --> G[Send through AgentMail]
  G -->|Success| H[Save message and sent time]
  H --> I[Advance founder stage]
  I --> J[Reload counters]
  G -->|Error| K[Stop run]
```
</details>

<!-- greptile_confidence_score:2 -->

<sub>Reviews (1) · Last reviewed commit: ["T12: send (approved only, every guardrai..."](https://github.com/niihhhall/yc-outreach/commit/6326e86cce1a9c0ec0ce509e607af4fadaba43c1) · [Reviewed by Greptile](https://www.greptile.com/?utm_source=greptile_review&utm_medium=github&utm_campaign=review_private)</sub>