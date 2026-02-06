# AGENTS.md

Repository rules for coding agents and contributors.

## Runtime and tooling

- Always use `uv` for Python workflows.
- Do not run `python` or `pip` directly.

## Architecture constraints

- Keep each source file at **500 lines or fewer**.
- If a file approaches the limit, split it by concern before adding more logic.
- Prefer small, focused modules (transport, state, handlers, UI, domain logic) over monolithic files.
- Use the `src/` layout with clear boundaries: `domain/`, `application/`, `ports/`, `adapters/`, `bootstrap/`, `shared/`.

## Command policy

- Run the bot with `uv run bot.py`.
- Run module commands with `uv run -m <module>`.
- Install dependencies with `uv pip install -r requirements.txt`.
- Create environments with `uv venv`.

## Examples

- `uv run bot.py`
- `uv run -m py_compile bot.py`
- `uv pip install -r requirements.txt`
