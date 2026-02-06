from __future__ import annotations

import asyncio
import time

from telegram import Bot
from telegram.constants import ChatAction

from src.domain.constants import LIVE_SPINNER_FRAMES
from src.shared.utils import _format_elapsed


class TeleBotLiveMixin:
    def _build_live_turn_preview(
        self,
        *,
        agent_text: str,
        status_text: str,
        started_at: float,
        frame_idx: int,
    ) -> str:
        frame = LIVE_SPINNER_FRAMES[frame_idx % len(LIVE_SPINNER_FRAMES)]
        elapsed = _format_elapsed(time.monotonic() - started_at)
        lines = [f"{frame} Working... {elapsed}", f"Status: {status_text}", ""]

        if agent_text.strip():
            preview = agent_text
            if len(preview) > 3600:
                preview = "...\n" + preview[-3600:]
            lines.append(preview)
        else:
            lines.append("Waiting for first token. Use /stop to interrupt.")
        return "\n".join(lines)

    async def _typing_pulse_loop(self, *, chat_id: int, bot: Bot, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            except Exception:
                pass
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=3.5)
            except asyncio.TimeoutError:
                continue

