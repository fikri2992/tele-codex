from __future__ import annotations

from pathlib import Path

STATE_PATH = Path("data/state.json")
DEFAULT_THREAD_SOURCE_KINDS = ["cli", "vscode", "exec", "appServer"]
LIVE_SPINNER_FRAMES = ["|", "/", "-", "\\"]
KNOWN_REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "none")
PERMISSION_PROFILES: dict[str, dict[str, object]] = {
    "read_only": {
        "label": "Read Only",
        "sandbox_type": "readOnly",
        "approval_policy": "on-request",
        "network_access": False,
        "description": (
            "Codex can read files in the current workspace. "
            "Approval is required to edit files or access the internet."
        ),
    },
    "default": {
        "label": "Default",
        "sandbox_type": "workspaceWrite",
        "approval_policy": "on-request",
        "network_access": True,
        "description": (
            "Codex can read and edit files in the current workspace, and run commands. "
            "Approval is required for internet or risky actions."
        ),
    },
    "full_access": {
        "label": "Full Access",
        "sandbox_type": "dangerFullAccess",
        "approval_policy": "never",
        "network_access": True,
        "description": (
            "Codex can edit files outside this workspace and access the internet "
            "without asking for approval."
        ),
    },
}
DEFAULT_PERMISSION_PROFILE = "full_access"
IGNORED_CODEX_STDERR_SUBSTRINGS = (
    "state db missing rollout path for thread",
    "state db record_discrepancy: list_threads_with_db_fallback",
    "Falling back on rollout system",
)
