# Glossary

- **company** — one YC startup record. **founder** — one person on its YC page.
- **stage** — last finished pipeline step of a record (`intake`…`send`).
- **source** (email) — `published` (person posted it) · `pattern` (matches ≥1 confirmed address) · `finder` (tool guess) · `guess`.
- **confidence** — confirmed · high · medium · low. Catch-all + not published ≤ high.
- **catch-all** — mail server that accepts every address; verifiers cannot prove a mailbox.
- **brief** — 5 lines: ICP, GTM motion, stage, signal, hook.
- **pitch order** — GTM owner → CEO → President/COO → CTO → others.
- **multi-thread** — contact founders of one company one per day; later emails name earlier ones.
- **gift** — work done for the company before asking (TAG: target, audit, gift).
- **gate** — automatic draft check before the human sees it.
- **approval** — operator's yes; nothing sends without it.
- **checkpoint** — LinkedIn/X security page (CAPTCHA, login, unusual activity).
- **role** (model) — `brain-fast|brain-cheap|brain-vision|brain-writer`, mapped to a model in config.
- **queue** — Temporal task queue: `pipeline` (Render) or `social` (InstaBox).
- **suppression** — permanent "never contact" entry (hashed email / LinkedIn / X + founder id); outlives founder records; checked before every send or social action.
- **sending domain** — domain of the sender inbox (`AGENTMAIL_INBOX`); the 20/day cap is per sending domain.
