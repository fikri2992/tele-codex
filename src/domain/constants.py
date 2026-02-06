from __future__ import annotations

from pathlib import Path

STATE_PATH = Path("data/state.json")
DEFAULT_THREAD_SOURCE_KINDS = ["cli", "vscode", "exec", "appServer"]
LIVE_SPINNER_FRAMES = ["|", "/", "-", "\\"]
KNOWN_REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "none")
IGNORED_CODEX_STDERR_SUBSTRINGS = (
    "state db missing rollout path for thread",
    "state db record_discrepancy: list_threads_with_db_fallback",
    "Falling back on rollout system",
)
