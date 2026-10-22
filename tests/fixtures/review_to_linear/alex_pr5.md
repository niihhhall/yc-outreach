<!-- alex-summary -->
## Alex review · Confidence 3/5 ●●●○○

**[High impact]** Add send stage, reply and bounce tracking, opt-out suppression, reporting

Merge after bounding reply attribution to the most recent preceding email, otherwise reply rates are inflated for founders with several sent drafts.

### Findings
1. 🟡 **P2** · **Reply counted against every earlier sent draft** [▶](https://github.com/niihhhall/yc-outreach/pull/5#discussion_r4348469354) `src/outreach/actions/track.py:136-137`

### Summary
- Adds `outreach send` with sending domain checks, guardrails, address re-verification and a dry run.
- Adds `sync-replies` to record replies and bounces and suppress opt-outs on every channel.
- Adds `report`, `status` and `notify` commands plus AgentMail, DNS and Slack adapters.

<details><summary><b>Files changed (16)</b></summary>

| File | Change | Issues |
|---|---|---|
| `.kiro/skills/reply-triage/SKILL.md` | +1 -0, Note P1 reply triage is built | none |
| `.kiro/specs/yc-outreach/tasks.md` | +1 -1, Mark task 12 complete | none |
| `README.md` | +1 -1, Document new CLI stages and commands | none |
| `config/guardrails.yaml` | +1 -0, Add optional `dkim_selector` setting | none |
| `src/outreach/actions/send.py` | +171 -0, New send stage with guardrails | none |
| `src/outreach/actions/track.py` | +162 -0, New reply and bounce sync, report | 1 P2 |
| `src/outreach/adapters/mailer.py` | +52 -0, Add mailer, DNS and inbox protocols | none |
| `src/outreach/cli.py` | +132 -7, Wire send, sync-replies, report, notify, status | none |
| `src/outreach/config.py` | +1 -0, Add `dkim_selector` config field | none |
| `src/outreach/domain/replies.py` | +52 -0, Add bounce detection and reply classifier | none |
| `src/outreach/services/agentmail.py` | +116 -0, Add AgentMail send and inbox client | none |
| `src/outreach/services/factory.py` | +24 -0, Add builders for mailer, inbox, DNS, notifier | none |
| `src/outreach/services/notify.py` | +71 -0, Add Google DoH resolver and notifiers | none |
| `tests/unit/test_cli.py` | +1 -3, updated | none |
| `tests/unit/test_send.py` | +248 -0, updated | none |
| `tests/unit/test_track.py` | +161 -0, updated | none |

</details>

<details open><summary><b>Diagram (flowchart)</b></summary>

```mermaid
flowchart TD
  A["List sent drafts"] --> B["Read inbox messages after earliest send"]
  B --> C{"Bounce?"}
  C -- "yes" --> D["Mark email invalid and suppress"]
  C -- "no" --> E["Match reply by in_reply_to or sender"]
  E --> F["Classify reply keywords"]
  F --> G{"Opt-out class?"}
  G -- "yes" --> H["Suppress every identity"]
  G -- "no" --> I["Record reply event"]
  I --> J["Report by company, role, copy_source"]
  J --> K["Attribution window has no upper bound, counts every earlier draft"]
```

</details>

<details><summary><b>Why this score</b></summary>

The send and tracking stages are well structured and tested, but reply attribution over-counts when a founder has more than one sent draft, which skews the report the playbook is tuned on.

</details>

<sub>Reviews (1) · Last reviewed commit: [a300ad4 Tracking: sync replies and bounces into events, suppress opt](https://github.com/niihhhall/yc-outreach/commit/a300ad49d4973edd1401bd8be5421d2af296f7ca) · Pushed fixes? Comment `/alex` to review again</sub>
<!-- alex-meta: {"reviews": 1, "head": "a300ad49d4973edd1401bd8be5421d2af296f7ca"} -->