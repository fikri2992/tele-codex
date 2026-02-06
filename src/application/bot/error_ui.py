from __future__ import annotations

import copy
import secrets
import time
from typing import Any

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup

from src.domain.models import QueuedTurn
from src.shared.utils import _truncate


class TeleBotErrorUIMixin:
    def _retry_store(self) -> dict[str, dict[str, Any]]:
        store = getattr(self, "_retry_tokens", None)
        if isinstance(store, dict):
            return store
        store = {}
        setattr(self, "_retry_tokens", store)
        return store

    def _cleanup_retry_store(self, *, max_age_s: float = 6 * 60 * 60) -> None:
        now = time.monotonic()
        store = self._retry_store()
        stale = [
            token
            for token, entry in store.items()
            if not isinstance(entry, dict) or (now - float(entry.get("created_at", 0.0)) > max_age_s)
        ]
        for token in stale:
            store.pop(token, None)

    def _remember_retry_item(self, *, chat_id: int, queued: QueuedTurn, error_text: str) -> str:
        self._cleanup_retry_store()
        token = secrets.token_hex(5)
        store = self._retry_store()
        store[token] = {
            "chat_id": chat_id,
            "item": copy.deepcopy(queued),
            "error": error_text,
            "created_at": time.monotonic(),
        }
        return token

    def _peek_retry_item(self, token: str) -> dict[str, Any] | None:
        self._cleanup_retry_store()
        entry = self._retry_store().get(token)
        return entry if isinstance(entry, dict) else None

    def _pop_retry_item(self, token: str) -> dict[str, Any] | None:
        self._cleanup_retry_store()
        entry = self._retry_store().pop(token, None)
        return entry if isinstance(entry, dict) else None

    def _error_card_markup(self, token: str) -> InlineKeyboardMarkup:
        keyboard = [
            [
                InlineKeyboardButton("Retry", callback_data=f"u:error:retry:{token}"),
                InlineKeyboardButton("Details", callback_data=f"u:error:detail:{token}"),
            ],
            [InlineKeyboardButton("Close", callback_data="u:error:close")],
        ]
        return InlineKeyboardMarkup(keyboard)

    async def _send_turn_error_card(
        self,
        *,
        chat_id: int,
        bot: Bot,
        queued: QueuedTurn,
        error_text: str,
        prefix: str = "Failed to run turn.",
    ) -> None:
        token = self._remember_retry_item(chat_id=chat_id, queued=queued, error_text=error_text)
        message = f"{prefix}\n{_truncate(error_text, 160)}"
        kwargs: dict[str, Any] = {
            "chat_id": chat_id,
            "text": message,
            "reply_markup": self._error_card_markup(token),
        }
        if queued.reply_to_message_id is not None:
            kwargs["reply_to_message_id"] = queued.reply_to_message_id
            kwargs["allow_sending_without_reply"] = True
        await bot.send_message(**kwargs)
