from __future__ import annotations

import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def _parse_bool(value: str | None, *, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _split_csv_ints(value: str) -> set[int]:
    out: set[int] = set()
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        out.add(int(part))
    return out


def _split_csv_paths(value: str) -> list[str]:
    out: list[str] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        out.append(str(Path(part).resolve()))
    return out


def _safe_mkdir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def _chunk_text(text: str, *, limit: int = 4000) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + limit, len(text))
        # Prefer splitting on a newline
        newline = text.rfind("\n", start, end)
        if newline > start + 200:
            end = newline + 1
        chunks.append(text[start:end])
        start = end
    return chunks


def _truncate(text: str, max_len: int) -> str:
    clean = text.strip()
    if len(clean) <= max_len:
        return clean
    if max_len <= 3:
        return clean[:max_len]
    return clean[: max_len - 3].rstrip() + "..."


def _mask_email(email: str) -> str:
    if "@" not in email:
        return email
    local, domain = email.split("@", 1)
    if not local:
        return f"*@{domain}"
    if len(local) == 1:
        return f"{local[0]}*@{domain}"
    if len(local) == 2:
        return f"{local[0]}*{local[1]}@{domain}"
    return f"{local[0]}***{local[-1]}@{domain}"


def _format_unix_ts(ts: int | None) -> str:
    if ts is None:
        return "unknown"
    dt = datetime.fromtimestamp(ts)
    now = datetime.now(dt.tzinfo)
    if dt.date() == now.date():
        return dt.strftime("%H:%M")
    return dt.strftime("%Y-%m-%d %H:%M")


def _format_relative_time(ts: int | None) -> str:
    if ts is None:
        return ""
    delta_s = ts - int(time.time())
    abs_s = abs(delta_s)
    if abs_s < 90:
        val = f"{abs_s}s"
    elif abs_s < 3600:
        val = f"{abs_s // 60}m"
    else:
        val = f"{abs_s // 3600}h"
    return f"in {val}" if delta_s >= 0 else f"{val} ago"


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _as_clean_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    clean = value.strip()
    return clean or None


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        raw = value.strip()
        if raw:
            try:
                return int(raw)
            except ValueError:
                return default
    return default


def _try_run_git(args: list[str], *, cwd: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    return out or None


def _normalize_git_origin(url: str) -> str:
    raw = url.strip()
    if not raw:
        return ""

    # Common scp-like syntax: git@github.com:owner/repo.git
    if raw.startswith("git@") and ":" in raw:
        host_part, path_part = raw.split(":", 1)
        host = host_part.split("@", 1)[-1]
        path = path_part.lstrip("/")
    else:
        parsed = urlparse(raw)
        host = parsed.netloc.split("@", 1)[-1]
        path = parsed.path.lstrip("/")
        if not host and raw and "/" in raw:
            # Fallback for non-standard strings
            parts = raw.split("/", 1)
            host = parts[0]
            path = parts[1] if len(parts) > 1 else ""

    if path.endswith(".git"):
        path = path[: -len(".git")]
    path = path.strip("/")
    host = host.strip().lower()
    path = path.strip().lower()
    return f"{host}/{path}" if host and path else raw.lower()


def _is_path_under(root: Path, candidate: Path) -> bool:
    try:
        root_resolved = root.resolve()
        cand_resolved = candidate.resolve()
        root_str = os.path.normcase(str(root_resolved))
        cand_str = os.path.normcase(str(cand_resolved))
        common = os.path.commonpath([root_str, cand_str])
        return common == root_str
    except Exception:
        return False

