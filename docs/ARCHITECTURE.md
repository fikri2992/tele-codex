# Tele-Codex Architecture

## Goals

- Keep Telegram transport logic separate from Codex app-server transport.
- Keep configuration/state/repo concerns isolated.
- Make runtime flow easy to trace from entrypoint to turn streaming.

## Module boundaries

- `bot.py`
  - Process entrypoint only.
  - Calls `src.bootstrap.app.run()`.

- `src/bootstrap/app.py`
  - Bootstraps settings and `TeleCodexBot`.
  - Registers Telegram command/message/callback handlers.
  - Owns application lifecycle (`initialize/start/polling/stop/shutdown`).

- `src/bootstrap/cli.py`
  - Console entrypoint for packaged tool usage (`telecodex`).
  - Resolves `--cwd` and launches bootstrap app.

- `src/domain/*`
  - Core domain values and models:
    - `constants.py`
    - `models.py`

- `src/application/bot/*`
  - Bot application workflows split by concern:
    - `core.py`
    - `commands.py`
    - `callbacks.py`
    - `approval_ui.py`
    - `resume_ui.py`
    - `model_ui.py`
    - `panel_ui.py`
    - `live.py`
    - `turns.py`
    - `approvals.py`

- `src/adapters/telegram/bot.py`
  - Telegram adapter composition root that assembles bot mixins.

- `src/adapters/codex/app_server.py`
  - Codex app-server client abstraction (`CodexAppServer`).
  - Thread/turn/model/config/account operations.
  - Server-request handling for approvals and dynamic tool responses.

- `src/adapters/codex/jsonrpc.py`
  - JSON-RPC process transport (`JsonRpcProcess`) and transport error type (`JsonRpcError`).

- `src/adapters/config/env.py`
  - `Settings` dataclass.
  - Environment parsing and validation.

- `src/adapters/storage/state_store.py`
  - Persistent local state load/save:
    - chat -> thread mapping
    - chat model selection
    - chat thinking level selection
    - chat permission profile selection
    - saved thread titles
    - pinned panel message IDs

- `src/adapters/repo/git_repo.py`
  - Detect current repository root and normalized git origin.
  - Supports repo-scoped session filtering.

- `src/shared/utils.py`
  - Shared formatting/path/git/string helpers.

- `src/ports/*`
  - Port interfaces for boundary contracts (evolution point for stricter dependency inversion).

## Runtime flow

1. `bot.py` starts `src.bootstrap.app.run()`.
2. `app.py` loads `Settings`, starts `TeleCodexBot`, registers handlers.
3. User sends a message in Telegram.
4. `TeleCodexBot.handle_text()` resolves thread/model/effort config.
5. `CodexAppServer.start_turn()` issues `turn/start` JSON-RPC request.
6. `JsonRpcProcess` streams notifications back to `TurnSession`.
7. `TeleCodexBot` renders progressive status and final response to Telegram.

## Why this structure

- Lower coupling:
  - Telegram code does not own transport internals.
  - RPC client does not depend on Telegram APIs.
- Easier maintenance:
  - Config/state changes are localized.
  - App-server protocol changes are localized.
- Safer feature work:
  - Model/thinking/session UX can evolve in focused `src/application/bot/*` modules without touching process transport.
