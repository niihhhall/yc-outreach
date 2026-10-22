---
name: outreach-copy
description: Draft the founder email, LinkedIn note, LinkedIn DM and X DM. Use at stage draft.
---
Inputs: brief, founder, pitch_rank, earlier contacts, and the founder's own offer / proof / gift (`actions/copy_select.py`: founder field > company gift_url > `config/playbook.yaml` by role > `settings.copy`). Role `brain-writer`.
Think first (6 Ps): people (this founder's role) · positioning (why the operator) · promise (outcome for them) · proof (one real number) · priority (why now) · process (how the trial works).
Rules:
- Open with the brief's hook (their fact), not with the sender.
- Gift first (TAG) only if a gift exists; otherwise the CTA asks permission: "Want me to put a short version together for <Company>?"
- One CTA: who/what/when/how, low effort ("15 min Thu or Fri?").
- Risk reversal: free 2-week trial; stop if no result.
- rank>1: name earlier contacts in one line ("I sent Aarush a test campaign").
- Caps: email ≤150 words + subject ≤7 words; LI note ≤200 chars; LI DM ≤80 words; X DM ≤60 words.
- Plain words, short sentences, no flattery, no "I hope this finds you well", no invented numbers; missing proof: no result line and no extra numbers. Missing offer: not drafted. Never leave or invent a placeholder.
Out: `drafts` rows per channel.
