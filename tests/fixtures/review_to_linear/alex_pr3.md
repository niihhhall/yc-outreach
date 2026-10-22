<!-- alex-summary -->
## Alex review · Confidence 3/5 ●●●○○

**[High impact]** Add draft and rules gate stages with a repo-wide no-dash rule

Fix the `has_fact` threshold bug in `gate.py` first: an empty-token fact silently disables the `no_fact` rule for every draft.

### Findings
1. 🟠 **P1** · **Empty-token fact disables the `no_fact` rule** [▶](https://github.com/niihhhall/yc-outreach/pull/3#discussion_r4347842600) `src/outreach/domain/gate.py:112`
2. 🟡 **P2** · **Unused `cfg` parameter in `write_review`** [▶](https://github.com/niihhhall/yc-outreach/pull/3#discussion_r4347842623) `src/outreach/cli.py:352`
3. 🟡 **P2** · **Missing summary renders `Summary: None` in review file** [▶](https://github.com/niihhhall/yc-outreach/pull/3#discussion_r4347842637) `src/outreach/cli.py:357`
4. 🟡 **P2** · **Founder header prints `None` for rank and title** [▶](https://github.com/niihhhall/yc-outreach/pull/3#discussion_r4347842650) `src/outreach/cli.py:360-361`
5. 🟡 **P2** · **Unreachable `+` branch makes number stripping dead** [▶](https://github.com/niihhhall/yc-outreach/pull/3#discussion_r4347842670) `src/outreach/domain/gate.py:92`
6. 🟡 **P2** · **Number formatting mismatch flags valid drafts as invented** [▶](https://github.com/niihhhall/yc-outreach/pull/3#discussion_r4347842677) `src/outreach/domain/gate.py:127`

### Summary
- Adds `outreach draft` to generate email, LinkedIn note and DM, and X DM per founder.
- Adds `outreach gate` with P1 rules, one rewrite, and `gate_notes` on the draft record.
- Adds `sanitize_dashes` and a strict no em or en dash rule, cleaning docs and config.

<details><summary><b>Files changed (21)</b></summary>

| File | Change | Issues |
|---|---|---|
| `.kiro/skills/company-research/SKILL.md` | +1 -1, Removes em dash from step 3 | none |
| `.kiro/skills/draft-gate/SKILL.md` | +1 -0, Documents gate code, CLI and extra checks | none |
| `.kiro/skills/social-sender/SKILL.md` | +1 -1, Replaces en dash in wait range | none |
| `.kiro/skills/temporal-sequence/SKILL.md` | +1 -1, Replaces em dash with colon | none |
| `.kiro/specs/yc-outreach/design.md` | +4 -4, Adds `gate_notes` field, removes dashes | none |
| `.kiro/specs/yc-outreach/requirements.md` | +14 -14, Replaces em dashes with colons | none |
| `.kiro/specs/yc-outreach/tasks.md` | +4 -4, Marks tasks 10 and 11 done | none |
| `.kiro/steering/guardrails.md` | +1 -1, Replaces en dash in social gap range | none |
| `.kiro/steering/style.md` | +5 -0, New strict no em or en dash rule | none |
| `CONTEXT.md` | +16 -16, Replaces em dashes with colons | none |
| `pyproject.toml` | +1 -1, Allows S603 and S607 in tests | none |
| `src/outreach/actions/brief.py` | +3 -2, Sanitizes dashes in brief and summary text | none |
| `src/outreach/actions/draft.py` | +207 -0, New draft stage using brain-writer per founder | none |
| `src/outreach/actions/gate.py` | +132 -0, New gate stage: check, rewrite once, record reasons | none |
| `src/outreach/cli.py` | +138 -1, Adds `draft` and `gate` commands and review file | 3 P2 |
| `src/outreach/domain/gate.py` | +185 -0, New rule checks: caps, CTA, placeholders, dashes, numbers | 1 P1, 2 P2 |
| `src/outreach/domain/models.py` | +1 -0, updated | none |
| `src/outreach/domain/text.py` | +28 -0, updated | none |
| `src/outreach/guardrails.py` | +4 -1, updated | none |
| `tests/unit/test_draft.py` | +176 -0, updated | none |
| `tests/unit/test_gate.py` | +146 -0, updated | none |

</details>

<details open><summary><b>Diagram (flowchart)</b></summary>

```mermaid
flowchart TD
  A["Draft text"] --> B["check_draft rules"]
  B --> C{"reasons?"}
  C -->|none| D["gate_result pass"]
  C -->|some| E{"placeholder only?"}
  E -->|yes| F["gate_result human"]
  E -->|no| G["Rewrite once via brain-writer"]
  G --> H["Re-check rules"]
  H --> I{"reasons?"}
  I -->|none| D
  I -->|some| F
  B --> J["has_fact: empty-token fact passes"]
```

</details>

<details><summary><b>Why this score</b></summary>

The new stages are well structured and tested, but the P1 `has_fact` bug silently disables the `no_fact` rule, and several smaller correctness issues in the gate and review file remain.

</details>

<sub>Reviews (1) · Last reviewed commit: [d4bc330 T11: gate rewrite keeps the trial and earlier-contact lines ](https://github.com/niihhhall/yc-outreach/commit/d4bc330e8a957a9fa21f12ebd300a3c508a14e4e) · Pushed fixes? Comment `/alex` to review again</sub>
<!-- alex-meta: {"reviews": 1, "head": "d4bc330e8a957a9fa21f12ebd300a3c508a14e4e"} -->