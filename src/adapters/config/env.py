from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from src.shared.utils import _parse_bool, _split_csv_ints, _split_csv_paths


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    allowed_user_ids: set[int]

    codex_bin: str
    codex_cwd: str
    codex_approval_policy: str
    codex_sandbox_type: str
    codex_writable_roots: list[str]
    codex_network_access: bool
    codex_log_stderr: bool


def _load_settings() -> Settings:
    load_dotenv()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Missing TELEGRAM_BOT_TOKEN")

    allowed_raw = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").strip()
    if not allowed_raw:
        raise SystemExit("Missing TELEGRAM_ALLOWED_USER_IDS (recommended for safety)")
    allowed_user_ids = _split_csv_ints(allowed_raw)

    codex_bin_raw = os.environ.get("CODEX_BIN", "codex").strip() or "codex"
    codex_bin_path = Path(codex_bin_raw)
    if codex_bin_path.is_file():
        codex_bin = str(codex_bin_path.resolve())
    else:
        found = shutil.which(codex_bin_raw)
        if not found:
            raise SystemExit(
                "Codex CLI not found. Install it and ensure it's on PATH, or set CODEX_BIN to the full path "
                "(e.g. C:\\Users\\you\\AppData\\Local\\Programs\\codex\\codex.exe)."
            )
        codex_bin = found
    codex_cwd = os.environ.get("CODEX_CWD", "").strip()
    if not codex_cwd:
        codex_cwd = str(Path.cwd().resolve())
    else:
        codex_cwd = str(Path(codex_cwd).resolve())

    codex_approval_policy = os.environ.get("CODEX_APPROVAL_POLICY", "on-request").strip()
    if codex_approval_policy not in {"untrusted", "on-failure", "on-request", "never"}:
        raise SystemExit(
            "Invalid CODEX_APPROVAL_POLICY. Expected one of: untrusted, on-failure, on-request, never"
        )

    codex_sandbox_type = os.environ.get("CODEX_SANDBOX_TYPE", "workspaceWrite").strip()
    if codex_sandbox_type not in {"workspaceWrite", "readOnly", "dangerFullAccess", "externalSandbox"}:
        raise SystemExit(
            "Invalid CODEX_SANDBOX_TYPE. Expected one of: workspaceWrite, readOnly, dangerFullAccess, externalSandbox"
        )

    writable_roots_raw = os.environ.get("CODEX_WRITABLE_ROOTS", "").strip()
    if writable_roots_raw:
        codex_writable_roots = _split_csv_paths(writable_roots_raw)
    else:
        codex_writable_roots = [codex_cwd]

    codex_network_access = _parse_bool(os.environ.get("CODEX_NETWORK_ACCESS"), default=False)
    codex_log_stderr = _parse_bool(os.environ.get("CODEX_LOG_STDERR"), default=True)

    return Settings(
        telegram_bot_token=token,
        allowed_user_ids=allowed_user_ids,
        codex_bin=codex_bin,
        codex_cwd=codex_cwd,
        codex_approval_policy=codex_approval_policy,
        codex_sandbox_type=codex_sandbox_type,
        codex_writable_roots=codex_writable_roots,
        codex_network_access=codex_network_access,
        codex_log_stderr=codex_log_stderr,
    )


