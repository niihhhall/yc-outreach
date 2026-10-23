---
inclusion: always
---
# Tech

Stack: Python 3.12, uv, pydantic v2, httpx, typer, pytest, ruff, mypy. Phase 2: temporalio, FastAPI.

Layers (`src/outreach/`): domain → adapters (Protocols) → services (vendor clients) → actions (stages) → workflows/workers → web, plugins/social.

Rules
1. Actions import adapters only, never a vendor SDK.
2. `config/settings.yaml` picks the provider per adapter and the model per role.
3. Idempotency key = `record_id:stage`; a finished stage is skipped on re-run.
4. Secrets come from env only; `.env.example` lists names.
5. LLM: OpenAI-compatible client; `model` = role (`brain-fast|brain-cheap|brain-vision|brain-writer`); output parsed to pydantic; parse fail → retry once → human queue.
6. Logs: JSON, with `company_id`, `founder_id`, `stage`, `workflow_id`.
7. Tests: one fixture unit test per action (write it first); live vendor tests marked `@pytest.mark.live`.
8. Temporal (Phase 2): workflow code is deterministic; all I/O in activities; every activity has retry policy + timeout.

Commands: `uv run pytest -m "not live"` · `uv run ruff check . && uv run mypy` · `uv run outreach run --input urls.txt`

## Workflow plans

Workflow plans: the plan step writes plan.md in the task's .agents/tasks/<id>/ folder listing files to change, files to read, tests to add and the order. Later steps read plan.md, codemap.md and only the listed files; they do not explore the repo again unless the plan is wrong (then update plan.md first).
