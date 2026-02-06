# tele-codex (Telegram <-> Codex)

Minimal Telegram bot that forwards chat messages to a local `codex app-server` process.

## Setup

1. Create venv + install deps (using `uv`):
   - `uv venv`
   - `uv pip install -r requirements.txt`

2. Configure env vars (create `.env` or set your shell environment):
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_ALLOWED_USER_IDS` (recommended for safety)

3. Ensure Codex CLI is installed and on PATH (or set `CODEX_BIN` to the full path).

4. Run:
   - `uv run python bot.py`

## Commands

- `/panel` show the session panel (buttons for New/Resume/Stop/Status/Rename/Pin)
- `/new [title]` start a fresh session for this chat
- `/resume` pick a prior Codex session for this repo (inline picker)
- `/rename [title]` rename current session
- `/stop` interrupt the active turn
- `/cancel` cancel an active prompt (search/rename)
- `/status` show bot + Codex status
- `/thread` show current thread id (debug)
- `/help` show help
