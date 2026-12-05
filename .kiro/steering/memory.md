---
inclusion: always
---
# Memory (MARKEYE-90)

Chats get summarized and details are lost. These rules keep the record outside the chat.

Order of trust: Linear and the repo (this folder, `docs/decisions.md`) win over any memory tool and over any chat summary.

## At the start of every session
1. Read `.kiro/steering/build-queue.md` and `docs/decisions.md`.
2. Call `memory_read` (no arguments) from the `memory` MCP server for the memory index. Load topics only when the task needs them.
3. Check Linear (project YC Outreach Pipeline) for the current state, then tell the operator what is next.

## After every operator decision
- Add one dated line to `docs/decisions.md` with the operator's own words in quotes. Commit and push it to main with the other doc changes of that piece of work.
- Call `memory_append_session` with a short summary of durable decisions (300 to 800 tokens, bullets, no play-by-play).

## Before a chat summary
The `memory-handover-before-summary` hook (`.kiro/hooks/`) runs: build queue, Linear, decisions log and a memory session note are brought up to date first.

## Never store
Founder data, reply text, email addresses of real people, or secret values. Refer to secrets by name only.

## Setup (operator machine)
- Memory server: `mcp-agent-memory` 1.1.1 (MIT), registered as `memory` in `~/.kiro/settings/mcp.json`, basic mode (no consolidation daemon, no AI backend, no network calls). Files: `~/.agent-memory/memory/MEMORY.md` (index) and `~/.agent-memory/sessions/`.
- Chat export: the operator may export full chats to a private folder outside git. The agent never commits them (they may hold founder data and keys).
