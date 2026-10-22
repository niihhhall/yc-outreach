<!-- alex-summary -->
## Alex review · Confidence 3/5 ●●●○○

**[High impact]** Add send, status and notify commands with full send guardrails

Fix the P1 first: one orphaned founder aborts the whole send run before any email is attempted.

### Findings
1. 🟠 **P1** · **Orphaned founder aborts entire send run** [▶](https://github.com/niihhhall/yc-outreach/pull/4#discussion_r4348391280) `src/outreach/actions/send.py:109`
2. 🟡 **P2** · **Missing sender domain crashes with traceback** [▶](https://github.com/niihhhall/yc-outreach/pull/4#discussion_r4348391299) `src/outreach/actions/send.py:121`
3. 🟡 **P2** · **Dry run ignores DNS domain readiness** [▶](https://github.com/niihhhall/yc-outreach/pull/4#discussion_r4348391309) `src/outreach/actions/send.py:124`
4. 🟡 **P2** · **Malformed 200 body crashes the run** [▶](https://github.com/niihhhall/yc-outreach/pull/4#discussion_r4348391316) `src/outreach/services/agentmail.py:84-86`
5. 🟡 **P2** · **Unused `cfg` parameter in `build_mailer`** [▶](https://github.com/niihhhall/yc-outreach/pull/4#discussion_r4348391322) `src/outreach/services/factory.py:139`
6. 🟡 **P2** · **Unused `log` and `logging` import** [▶](https://github.com/niihhhall/yc-outreach/pull/4#discussion_r4348391327) `src/outreach/services/notify.py:18`

### Summary
- Adds `outreach send --approved [--dry-run]`, emailing only approved drafts that pass every guardrail.
- Adds `outreach status` per-company table and `outreach notify` approval summary to Slack or stdout.
- Adds AgentMail mailer, Google DoH DNS resolver, Slack notifier and the `dkim_selector` config key.

<details><summary><b>Files changed (12)</b></summary>

| File | Change | Issues |
|---|---|---|
| `.kiro/specs/yc-outreach/tasks.md` | +1 -1, Mark task 12 complete | none |
| `README.md` | +1 -1, Document new commands, run still stub | none |
| `config/guardrails.yaml` | +1 -0, Add optional `dkim_selector` setting | none |
| `src/outreach/actions/send.py` | +171 -0, New send stage with guardrails | 1 P1, 2 P2 |
| `src/outreach/adapters/mailer.py` | +36 -0, Mailer, DNS and notifier protocols | none |
| `src/outreach/cli.py` | +90 -7, Wire status, send and notify commands | none |
| `src/outreach/config.py` | +1 -0, Add `dkim_selector` to email guardrails | none |
| `src/outreach/services/agentmail.py` | +86 -0, AgentMail send client, no retries | 1 P2 |
| `src/outreach/services/factory.py` | +19 -0, Build mailer, DNS and notifier | 1 P2 |
| `src/outreach/services/notify.py` | +71 -0, Google DoH resolver and notifiers | 1 P2 |
| `tests/unit/test_cli.py` | +1 -3, Drop status and send stub tests | none |
| `tests/unit/test_send.py` | +248 -0, New send stage tests with fakes | none |

</details>

<details open><summary><b>Diagram (flowchart)</b></summary>

```mermaid
flowchart TD
  A["Queue approved unsent drafts"] --> B["Check sending domain records"]
  B --> C{"Domain ready?"}
  C -->|"no"| D["Block every draft"]
  C -->|"yes"| E["Build counters from sent drafts"]
  E --> F["Resolve founder for each sent draft"]
  F --> G["Orphaned founder raises NotFoundError, run aborts"]
  E --> H["Per draft: can_send_email guardrails"]
  H --> I{"Allowed?"}
  I -->|"no"| J["Record blocked reasons"]
  I -->|"yes"| K["Re-verify, send, record sent_at"]
```

</details>

<details><summary><b>Why this score</b></summary>

The send stage is well guarded and well tested, but the P1 aborts a whole run on one orphaned founder, and several unguarded error paths surface raw tracebacks. Address the feedback before merging.

</details>

<sub>Reviews (1) · Last reviewed commit: [6326e86 T12: send (approved only, every guardrail, SPF/DMARC/DKIM ch](https://github.com/niihhhall/yc-outreach/commit/6326e86cce1a9c0ec0ce509e607af4fadaba43c1) · Pushed fixes? Comment `/alex` to review again</sub>
<!-- alex-meta: {"reviews": 1, "head": "6326e86cce1a9c0ec0ce509e607af4fadaba43c1"} -->