# tele-codex (Telegram <-> Codex)

Minimal Telegram bot that forwards chat messages to a local `codex app-server` process.

## Setup

1. Install deps:
   - `python -m venv .venv`
   - `./.venv/Scripts/pip install -r requirements.txt`

2. Configure env vars (create `.env` or set your shell environment):
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_ALLOWED_USER_IDS` (recommended for safety)

3. Ensure Codex CLI is installed and on PATH (or set `CODEX_BIN` to the full path).

4. Run:
   - `./.venv/Scripts/python bot.py`

## Commands

- `/new` start a fresh Codex thread for this chat
- `/thread` show current thread id
- `/status` show bot + Codex status
- `/help` show help
