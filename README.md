# tele-codex (Telegram <-> Codex)

Minimal Telegram bot that forwards chat messages to a local `codex app-server` process.

## Project structure

- `bot.py` thin entrypoint (`src.bootstrap.app.run`)
- `src/bootstrap/app.py` app bootstrap + Telegram handler registration
- `src/domain/` domain models + constants
- `src/application/bot/` bot application workflows (core, commands, callbacks, UI, turns, approvals)
- `src/adapters/codex/` Codex app-server + JSON-RPC transport
- `src/adapters/telegram/` Telegram adapter composition root
- `src/adapters/config/` environment-based settings loader
- `src/adapters/storage/` persistent state store
- `src/adapters/repo/` git/repo metadata adapter
- `src/ports/` protocol boundaries (ports)
- `src/shared/` shared utilities
- `docs/ARCHITECTURE.md` high-level architecture and data flow

## Setup

1. Configure env vars (create `.env` or set your shell environment):
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_ALLOWED_USER_IDS` (recommended for safety)
   - Permission profile is managed in chat via `/approval` (no `CODEX_APPROVAL_POLICY` env var).

2. Ensure Codex CLI is installed and on PATH (or set `CODEX_BIN` to the full path).

3. Install as a global tool (recommended):
   - `uv tool install --editable .`
   - Run from any folder:
     - `telecodex run --cwd .`

4. Local dev mode (alternative):
   - Create venv + install deps (using `uv`):
   - `uv venv`
   - `uv pip install -r requirements.txt`
   - Run:
   - `uv run bot.py`

## Commands

- `/panel` show the session panel (buttons for New/Resume/Stop/Status/Model/Queue/Rename/Pin)
- `/new [title]` start a fresh session for this chat
- `/resume` pick a prior Codex session for this repo (inline picker)
- `/rename [title]` rename current session
- `/approval [read_only|default|full_access|reset]` set permission profile (sandbox + approvals)
- `/model [id|default]` select model for this chat (2-step inline flow: model -> thinking level)
- `/queue` show queued messages/reviews/commits for this chat
- `/review [branch <name>|commit <sha>|custom <instructions>]` run Codex code review (default: uncommitted changes)
- `/commit [instructions]` create one git commit for current changes using commit model profile (`gpt-5.1-codex-mini`, `medium`)
- `/stop` interrupt the active turn
- `/cancel` cancel an active prompt (search/rename)
- `/status [full]` show compact status or full diagnostics
- `/thread` show current thread id (debug)
- `/help` show help
- Send a photo/image (optional caption) to run multimodal prompts.
