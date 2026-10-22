<!-- greptile_summary -->

<h2><a href="https://app.greptile.com/api/retrigger?id=85960847"><picture><source media="(prefers-color-scheme: dark)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/RetriggerDark.svg?v=2"><source media="(prefers-color-scheme: light)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/Retrigger.svg?v=2"><img alt="Retrigger" src="https://greptile-static-assets.s3.amazonaws.com/badges/Retrigger.svg?v=2" align="right"></picture></a><a href="https://app.greptile.com/markeye/github/niihhhall/yc-outreach/-/pull/5"><picture><source media="(prefers-color-scheme: dark)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/ViewInGreptileDark.svg?v=2"><source media="(prefers-color-scheme: light)" srcset="https://greptile-static-assets.s3.amazonaws.com/badges/ViewInGreptile.svg?v=2"><img alt="View in Greptile" src="https://greptile-static-assets.s3.amazonaws.com/badges/ViewInGreptile.svg?v=2" align="right"></picture></a>Confidence Score: 0/5</h2>

**[Medium impact]** The PR reaches the outbound email and reply\-tracking workflow for approved outreach\.

This PR needs changes before merging because false mail can block founders, failed opt-outs stay unfinished, and send retries can deliver duplicates.

<h2>Findings</h2>

1. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;<img alt="Security" src="https://greptile-static-assets.s3.amazonaws.com/badges/Security.svg?v=2" align="top">&nbsp;**False mail blocks founders** <a href="https://github.com/niihhhall/yc-outreach/pull/5#discussion_r4348454981">▶</a>
2. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Failed opt\-outs never retry** <a href="https://github.com/niihhhall/yc-outreach/pull/5#discussion_r4348454987">▶</a>
3. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Opt\-outs miss other identities** <a href="https://github.com/niihhhall/yc-outreach/pull/5#discussion_r4348454997">▶</a>
4. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Uncertain sends happen again** <a href="https://github.com/niihhhall/yc-outreach/pull/5#discussion_r4348455002">▶</a>
5. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Overlapping runs send twice** <a href="https://github.com/niihhhall/yc-outreach/pull/5#discussion_r4348455013">▶</a>
6. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Replies count for multiple emails** <a href="https://github.com/niihhhall/yc-outreach/pull/5#discussion_r4348455021">▶</a>
7. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Longer opt\-outs are missed** <a href="https://github.com/niihhhall/yc-outreach/pull/5#discussion_r4348455032">▶</a>
8. <img alt="P1" src="https://greptile-static-assets.s3.amazonaws.com/badges/p1.svg?v=9" align="top">&nbsp;**Old opt\-outs stay unread** <a href="https://github.com/niihhhall/yc-outreach/pull/5#discussion_r4348455041">▶</a>
9. <img alt="P2" src="https://greptile-static-assets.s3.amazonaws.com/badges/p2.svg?v=9" align="top">&nbsp;**Address checks disappear silently** <a href="https://github.com/niihhhall/yc-outreach/pull/5#discussion_r4348455063">▶</a>
10. <img alt="P2" src="https://greptile-static-assets.s3.amazonaws.com/badges/p2.svg?v=9" align="top">&nbsp;**Dry runs overstate sends** <a href="https://github.com/niihhhall/yc-outreach/pull/5#discussion_r4348455078">▶</a>

<h3>Summary</h3>

This PR adds approved email sending, inbox reply tracking, opt-outs, bounce tracking, reports, and approval notifications.

- Approved email drafts can now be sent through AgentMail.
- Inbox replies and bounces are recorded against sent emails.
- The report groups outreach results by company, role, and copy source.
- The status command shows outreach progress for each company.
- Approval reminders go to Slack when it is configured, or to the terminal.

<details open><summary><h3>Diagram</h3></summary>

```mermaid
%%{init: {'theme': 'neutral'}}%%
flowchart TD
  A[Approved drafts] --> B[Domain and send checks]
  B --> C[AgentMail send]
  C --> D[Save sent draft]
  E[AgentMail inbox] --> F[Match founder]
  F --> G[Classify preview]
  G --> H[Save event]
  H --> I[Invalidate bounced address or save opt-out]
  D --> J[Report by company, role, and copy_source]
  H --> J
```
</details>

<!-- greptile_confidence_score:0 -->

<sub>Reviews (1) · Last reviewed commit: ["Tracking: sync replies and bounces into ..."](https://github.com/niihhhall/yc-outreach/commit/a300ad49d4973edd1401bd8be5421d2af296f7ca) · [Reviewed by Greptile](https://www.greptile.com/?utm_source=greptile_review&utm_medium=github&utm_campaign=review_private)</sub>