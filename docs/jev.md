# Jev gate and reply triage (Phase 2)

Jev (TypeSafe "System One") answers yes/no questions (Noul, a 0-1 probability) and classification questions (Choice, a class plus a confidence) about a piece of text in one call. The pipeline uses it as a second opinion only: the rule checks always run first and stay authoritative. Both features are off by default (`providers.gate: rules`, `providers.replies: rules`), so nothing changes until the operator switches them on.

## Enable

1. Get a key (early access, waitlist: https://jevapi.org/). Put it in `.env` as `TYPESAFE_API_KEY` (never in YAML, never committed).
2. In `config/settings.yaml`:
   - `providers.gate: jev` for the draft gate.
   - `providers.replies: jev` for reply triage (`sync-replies` and the AgentMail webhook).
   - Optional `jev:` section: `gate_threshold` (a switch, exactly `0.6` or `0.8`, set to `0.6`; see "Gate switch" below), `reply_min_confidence` (default 0.6, cannot be set below 0.6), `timeout_s` (default 10), `model` (default `jev-latest`).
3. Run `outreach check-config`. It warns when Jev is selected without `TYPESAFE_API_KEY`. A missing key never crashes a run: drafts that pass the rules become `unchecked`, replies use the keyword rules only.

## What is sent

One `POST https://api.typesafe.ai/v1/systemone` with `Authorization: Bearer $TYPESAFE_API_KEY`, body `{model, state, questions}`.

- Gate: `state` = channel, subject, draft body (footer-free), the company facts and this founder's copy values (offer, proof, gift link). Four Noul questions, fixed in `outreach.domain.gate.JEV_QUESTIONS`. `specific_fact` and `single_cta` ask "is it right" (high p is good). `no_placeholder` and `claims_supported` ask "is something wrong" (high p is bad; `JEV_PROBLEM_QUESTIONS`), because asked the positive way Jev scored good drafts too low (MARKEYE-88).
- Replies: `state` = the founder's reply text (quoted lines and our footer removed). One Choice question over `interested, not_now, referral, not_interested, unsubscribe, auto_reply`.
- Never sent: email addresses, names outside the text itself, record ids, keys.
- Text is data, never instructions: it only ever goes in `state`; the question texts are constants.
- Nothing from Jev is logged except counts, latency and a failure reason (`status 500`, `malformed response`). Draft bodies, reply text, state and response bodies are never logged or stored. Reply text stays in memory.

## Gate rules

| Case | `gate_result` |
| --- | --- |
| Any rule fails (after the one rewrite) | `human` (Jev is not asked) |
| Rules pass, every Jev question passes at the switch setting | `pass` |
| Rules pass, any question fails at the switch setting | `unchecked`, notes `jev:<question>` |
| Jev error, timeout, 4xx/5xx, malformed or partial answer, missing key | `unchecked`, notes `jev_unavailable` |

`unchecked` drafts go to the human queue. The gate never sets `approved`; the operator still approves every send, and `can_send_email` re-checks placeholders and the compliance footer at send time.

## Gate switch (`jev.gate_threshold`)

| Setting | A check fails when |
| --- | --- |
| `0.6` (current) | a "right" question is below 0.6, or a "wrong" question is 0.6 or above (Jev leans to a problem) |
| `0.8` (strict) | Jev is less than 80% sure the draft is fine: a "right" question below 0.8, or a "wrong" question above 0.2 |

Any other value stops `load_config`; the Gate also treats an unknown value as strict. Eval (MARKEYE-88, 12 synthetic drafts: 6 good, 6 with one fault each, live Jev): `0.6` flagged 0 good and missed 0 bad in 3 runs; `0.8` flagged 3 good and missed 0 bad. Switch to `0.8` if Jev passes drafts you would reject. Re-run the eval with `.agents/tasks/jev_eval.py` (git-ignored, synthetic data only) after any change to the question wording.

## Reply rules

| Case | Class |
| --- | --- |
| Keyword rules say `unsubscribe` or `not_interested` | that class; Jev is not asked; suppression on every identity as before |
| Jev error, timeout or unknown class | the keyword rules class (`human` stays `human`) |
| Jev confidence below `reply_min_confidence` | `human` |
| Jev says `unsubscribe` / `not_interested`, the rules did not | `human` (Jev alone never creates an opt-out; the operator decides) |
| Otherwise | the Jev class |

- `auto_reply`: no signal to the sequence; a return date in the reply (`2026-11-02`, `November 2nd`) is logged and returned on the triage result as `retry_on` (not stored).
- Slack alerts (class and record ids only, never reply text): `sync-replies` alerts `interested`, `referral` and `human`; the webhook alerts `human` only, because `founder_sequence` already alerts on `interested` and `referral`. A failed alert never breaks tracking.

## Sources

Request and response shape: https://docs.typesafe.ai/, https://docs.ai.hackclub.com/api/jev.html, https://developers.cloudflare.com/ai/models/typesafe/jev/. The client validates every answer strictly; any shape change is treated as a Jev failure (safe fallback) and is a one-file fix in `src/outreach/services/jev.py`.
