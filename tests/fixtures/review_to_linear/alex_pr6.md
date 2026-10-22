<!-- alex-summary -->
## Alex review · Confidence 3/5 ●●●○○

**[High impact]** Add full `outreach run` pipeline and pasted Airtable row intake

Fix the pasted-row dedupe first: canonical YC URLs are silently skipped on the real Airtable path.

### Findings
1. 🟠 **P1** · **Pasted canonical YC URLs skipped as duplicates** [▶](https://github.com/niihhhall/yc-outreach/pull/6#discussion_r4348535486) `src/outreach/services/airtable.py:418-420`
2. 🟡 **P2** · **Non-object JSON error body raises AttributeError** [▶](https://github.com/niihhhall/yc-outreach/pull/6#discussion_r4348535498) `src/outreach/services/agentmail.py:82-83`
3. 🟡 **P2** · **Unused logger in notify module** [▶](https://github.com/niihhhall/yc-outreach/pull/6#discussion_r4348535520) `src/outreach/services/notify.py:18`

### Summary
- Adds `outreach run`, chaining intake, research, emails, brief and optional draft plus gate.
- Pasted Airtable rows with a `yc_url` and no `stage` are filled in place, never deleted.
- Adds `send`, `sync-replies`, `report` and `notify` commands with DNS and guardrail checks.

<details><summary><b>Files changed (23)</b></summary>

| File | Change | Issues |
|---|---|---|
| `.kiro/skills/reply-triage/SKILL.md` | +1 -0, Document sync-replies and report commands | none |
| `.kiro/skills/yc-intake/SKILL.md` | +1 -0, Document pasted Airtable row intake | none |
| `.kiro/specs/yc-outreach/tasks.md` | +1 -1, Mark T12 CLI task done | none |
| `README.md` | +2 -2, Update run, send and stage docs | none |
| `config/guardrails.yaml` | +1 -0, Add optional `dkim_selector` setting | none |
| `src/outreach/actions/intake.py` | +26 -0, Add `adopt_pasted` for Airtable rows | none |
| `src/outreach/actions/pipeline.py` | +112 -0, New `Pipeline` running every stage | none |
| `src/outreach/actions/send.py` | +171 -0, New `Sender` with guardrails and dry run | none |
| `src/outreach/actions/track.py` | +162 -0, New `Tracker` for replies and reporting | none |
| `src/outreach/adapters/mailer.py` | +52 -0, Add mailer, DNS and inbox protocols | none |
| `src/outreach/adapters/store.py` | +4 -0, Add pasted-row store methods | none |
| `src/outreach/cli.py` | +195 -15, Wire run, status, send, sync-replies, report, notify | none |
| `src/outreach/config.py` | +1 -0, Add `dkim_selector` config field | none |
| `src/outreach/domain/replies.py` | +52 -0, updated | none |
| `src/outreach/services/agentmail.py` | +116 -0, updated | 1 P2 |
| `src/outreach/services/airtable.py` | +18 -0, updated | 1 P1 |
| `src/outreach/services/factory.py` | +24 -0, updated | none |
| `src/outreach/services/memory_store.py` | +21 -0, updated | none |
| `src/outreach/services/notify.py` | +71 -0, updated | 1 P2 |
| `tests/unit/test_cli.py` | +23 -7, updated | none |
| `tests/unit/test_pipeline.py` | +106 -0, updated | none |
| `tests/unit/test_send.py` | +248 -0, updated | none |
| `tests/unit/test_track.py` | +163 -0, updated | none |

</details>

<details open><summary><b>Diagram (flowchart)</b></summary>

```mermaid
flowchart TD
  A["outreach run"] --> B["Intake: file URLs"]
  A --> C["adopt_pasted: Airtable rows"]
  C --> D["normalize_yc_url"]
  D --> E["find_company_by_yc_url"]
  E --> F["Match is the pasted row itself"]
  F --> G["Reported duplicate, row never adopted"]
  E --> H["adopt_pasted_company fills row"]
  H --> I["research, emails, brief"]
  I --> J["draft + gate when --draft"]
```

</details>

<details><summary><b>Why this score</b></summary>

Large, well-structured feature with tests, but the P1 dedupe bug silently drops the most common pasted URL on the real Airtable path while tests pass.

</details>

<sub>Reviews (1) · Last reviewed commit: [fe15a9f outreach run: every stage in order, Airtable pasted rows fil](https://github.com/niihhhall/yc-outreach/commit/fe15a9f423926ae47828d518ece2f4654d82bdd5) · Pushed fixes? Comment `/alex` to review again</sub>
<!-- alex-meta: {"reviews": 1, "head": "fe15a9f423926ae47828d518ece2f4654d82bdd5"} -->