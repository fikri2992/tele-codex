from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any


@dataclass
class PendingApproval:
    decision_fut: asyncio.Future[str]
    chat_id: int
    prompt_message_id: int | None = None
    method: str | None = None
    params: dict[str, Any] | None = None


@dataclass
class ResumePickerState:
    mode: str  # active|archived|all
    query: str = ""
    page: int = 0
    message_id: int | None = None


@dataclass
class ChatInputState:
    kind: str  # resume_search|rename
    message_id: int | None = None


@dataclass
class QueuedTurn:
    kind: str  # message|review|commit
    text: str | None = None
    input_items: list[dict[str, Any]] | None = None
    review_target: dict[str, Any] | None = None
    reply_to_message_id: int | None = None

