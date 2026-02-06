from __future__ import annotations

from typing import Any

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from src.domain.models import QueuedTurn
from src.shared.utils import _truncate


class TeleBotQueueUIMixin:
    def _mode_badge(self, chat_id: int) -> str:
        if chat_id in self._active_turns:
            kind_map = getattr(self, "_active_turn_kind_by_chat", {})
            kind = kind_map.get(chat_id) if isinstance(kind_map, dict) else None
            if kind == "review":
                return "review"
            if kind == "commit":
                return "commit"
            return "chat"
        head = (self._queued_turns.get(chat_id) or [None])[0]
        if isinstance(head, QueuedTurn):
            if head.kind == "review":
                queued_kind = "review"
            elif head.kind == "commit":
                queued_kind = "commit"
            else:
                queued_kind = "chat"
            return f"queued({queued_kind})"
        return "idle"

    def _queue_preview(self, item: QueuedTurn) -> str:
        if item.kind == "review":
            target = item.review_target if isinstance(item.review_target, dict) else {}
            target_type = str(target.get("type") or "").strip()
            if target_type == "baseBranch":
                branch = str(target.get("branch") or "").strip()
                return f"[review] branch {branch}" if branch else "[review] branch"
            if target_type == "commit":
                sha = str(target.get("sha") or "").strip()
                return f"[review] commit {sha}" if sha else "[review] commit"
            if target_type == "custom":
                instructions = str(target.get("instructions") or "").strip()
                return f"[review] {_truncate(' '.join(instructions.split()), 56)}"
            return "[review] uncommitted changes"
        if item.kind == "commit":
            text = " ".join((item.text or "").split()).strip()
            if text:
                return f"[commit] {_truncate(text, 60)}"
            return "[commit] current changes"
        inputs = item.input_items if isinstance(item.input_items, list) else []
        has_image = any(
            isinstance(entry, dict) and str(entry.get("type") or "").strip() in {"localImage", "image"}
            for entry in inputs
        )
        if has_image:
            caption = " ".join((item.text or "").split()).strip()
            if caption:
                return f"[image] {_truncate(caption, 60)}"
            return "[image] (no caption)"
        text = item.text or ""
        return _truncate(" ".join(text.split()), 72)

    def _build_queue_summary(self, chat_id: int) -> str:
        queued = self._queued_turns.get(chat_id) or []
        lines = [
            f"Queue: {len(queued)} pending",
            f"Mode: {self._mode_badge(chat_id)}",
        ]
        if not queued:
            lines.append("No queued messages.")
            return "\n".join(lines)

        lines.append("")
        lines.append("Next messages:")
        for idx, item in enumerate(queued[:5], start=1):
            lines.append(f"{idx}. {self._queue_preview(item)}")
        if len(queued) > 5:
            lines.append(f"... +{len(queued) - 5} more")
        return "\n".join(lines)

    def _queue_manager_text(self, chat_id: int) -> str:
        queued = self._queued_turns.get(chat_id) or []
        lines = [
            "Queue manager",
            f"Mode: {self._mode_badge(chat_id)}",
            f"Pending: {len(queued)}",
        ]
        if chat_id in self._active_turns:
            lines.append("Active turn running; actions apply to pending queue only.")
        if not queued:
            lines.append("Queue is empty.")
            return "\n".join(lines)
        lines.append("")
        lines.append("Pending items:")
        for idx, item in enumerate(queued[:8], start=1):
            lines.append(f"{idx}. {self._queue_preview(item)}")
        if len(queued) > 8:
            lines.append(f"... +{len(queued) - 8} more")
        return "\n".join(lines)

    def _queue_manager_markup(self) -> InlineKeyboardMarkup:
        keyboard = [
            [
                InlineKeyboardButton("Run next", callback_data="u:queue:run"),
                InlineKeyboardButton("Drop next", callback_data="u:queue:drop"),
            ],
            [
                InlineKeyboardButton("Clear all", callback_data="u:queue:clear"),
                InlineKeyboardButton("Refresh", callback_data="u:queue:refresh"),
            ],
            [InlineKeyboardButton("Close", callback_data="u:queue:close")],
        ]
        return InlineKeyboardMarkup(keyboard)

    async def _render_queue_manager(
        self,
        chat_id: int,
        bot: Bot,
        *,
        reply_to: Any | None = None,
        edit_message_id: int | None = None,
    ) -> None:
        text = self._queue_manager_text(chat_id)
        markup = self._queue_manager_markup()

        if edit_message_id is not None:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=edit_message_id,
                    text=text,
                    reply_markup=markup,
                )
                return
            except BadRequest as e:
                if "message is not modified" in str(e).lower():
                    return

        if reply_to is not None:
            await reply_to.reply_text(text, reply_markup=markup)
        else:
            await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
