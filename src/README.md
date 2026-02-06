# src/ layout guide

This project uses a clean, layered `src/` architecture.

## Folders

- `bootstrap/`
  - Application startup and wiring.
  - Entry orchestration (`app.py`) for Telegram polling lifecycle.

- `domain/`
  - Pure domain data and constants.
  - No framework or I/O concerns.

- `application/`
  - Use-case workflows and orchestration logic.
  - `application/bot/` contains bot behaviors split by concern:
    - core
    - commands
    - callbacks
    - ui renderers
    - turn streaming
    - approvals

- `ports/`
  - Boundary interfaces (protocol contracts).
  - Defines what application logic expects from adapters.

- `adapters/`
  - Concrete implementations for external systems:
    - `adapters/telegram/` Telegram framework integration
    - `adapters/codex/` Codex app-server + JSON-RPC transport
    - `adapters/config/` env-based settings loader
    - `adapters/storage/` persisted state handling
    - `adapters/repo/` git/repo metadata access

- `shared/`
  - Cross-cutting helpers used by multiple layers.
  - Keep generic and side-effect-light where possible.

## Dependency direction

- `bootstrap` -> `application` + `adapters`
- `application` -> `domain` (+ ports, shared)
- `adapters` -> `domain`/`ports` (+ shared)
- `domain` -> no adapter dependencies

Keep dependency direction inward to avoid tight coupling.
