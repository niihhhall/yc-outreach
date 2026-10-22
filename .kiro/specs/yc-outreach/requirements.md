# Requirements (EARS)

R1 Intake — WHEN the operator gives URLs or a screenshot, THE SYSTEM SHALL create one `company` record per YC company (name, yc_url, website), skipping duplicates.
R2 Research — WHEN a company is at stage `intake`, THE SYSTEM SHALL extract the YC page and website and store every founder (name, title, linkedin_url, x_handle).
R3 Email find — WHEN a founder has no email, THE SYSTEM SHALL try in order: published address → `firstname@domain` pattern (if ≥1 confirmed address shares it) → finder → Exa agent, and store email + `source`.
R4 Verify — WHEN an email is found, THE SYSTEM SHALL verify it (Reoon, then MillionVerifier on `unknown`) and store `status` + `confidence` (confirmed | high | medium | low). Confidence follows the table in the email-waterfall skill; catch-all never counts as confirmed unless `source = published`; `invalid` is dropped.
R5 Brief — THE SYSTEM SHALL store a 1-sentence summary and a 5-line brief (ICP, GTM motion, stage, signal, hook) per company, using only fetched facts.
R6 Plan — THE SYSTEM SHALL store founder count and pitch order (GTM owner → CEO → President/COO → CTO → others).
R7 Drafts — THE SYSTEM SHALL create per founder: email (≤150 words), LinkedIn note (≤200 chars), LinkedIn DM (≤80 words), X DM (≤60 words); each with 1 company-specific fact and 1 CTA; later founders' emails name earlier contacts.
R8 Gate — IF a draft lacks a fact or CTA, exceeds its cap, or holds a placeholder, THEN THE SYSTEM SHALL rewrite once, then queue it for the operator.
R9 Approval — THE SYSTEM SHALL send nothing until the operator sets `approved = true`.
R10 Send — WHEN approved, and only if the guardrail check passes (caps, suppression list, confidence, compliance footer), THE SYSTEM SHALL send email via AgentMail and log message id.
R11 Replies (P2) — WHEN a reply arrives, THE SYSTEM SHALL classify it and stop, pause or alert per class.
R12 Social (P2, opt-in) — WHERE `SOCIAL_ENABLED=true`, THE SYSTEM SHALL send LinkedIn/X actions within caps and stop all social tasks on any checkpoint.
R13 Idempotency — THE SYSTEM SHALL skip finished stages on re-run.
R14 Observability — THE SYSTEM SHALL log JSON per stage and alert Slack on a final failure.
