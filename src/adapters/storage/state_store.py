from __future__ import annotations

import json
from typing import Any

from src.domain.constants import STATE_PATH
from src.shared.utils import _safe_mkdir


def _load_state() -> dict[str, Any]:
    def default_state() -> dict[str, Any]:
        return {
            "chat_threads": {},
            "chat_models": {},
            "chat_efforts": {},
            "chat_permissions": {},
            "thread_titles": {},
            "thread_subtitles": {},
            "chat_panels": {},
        }

    if not STATE_PATH.exists():
        return default_state()
    try:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return default_state()
        raw.setdefault("chat_threads", {})
        raw.setdefault("chat_models", {})
        raw.setdefault("chat_efforts", {})
        raw.setdefault("chat_permissions", {})
        raw.setdefault("thread_titles", {})
        raw.setdefault("thread_subtitles", {})
        raw.setdefault("chat_panels", {})
        return raw
    except Exception:
        return default_state()


def _save_state(state: dict[str, Any]) -> None:
    _safe_mkdir(STATE_PATH.parent)
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
