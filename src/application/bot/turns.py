from __future__ import annotations

import asyncio
import time

from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from src.adapters.telegram.formatting import _markdown_to_telegram_html
from src.domain.models import ChatInputState
from src.shared.utils import _chunk_text, _truncate


class TeleBotTurnsMixin:
    async def handle_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        message = update.effective_message
        chat_id = update.effective_chat.id
        text = (message.text or "").strip()
        if not text:
            return

        pending_input = self._chat_input.get(chat_id)
        if pending_input is not None:
            if pending_input.kind == "resume_search":
                self._chat_input.pop(chat_id, None)
                picker = self._resume_picker.get(chat_id)
                if picker is None or pending_input.message_id is None:
                    await message.reply_text("No active session picker. Use /resume.")
                    return
                picker.query = text
                picker.page = 0
                await self._render_resume_picker(chat_id, context.bot, edit_message_id=pending_input.message_id)
                return
            if pending_input.kind == "rename":
                self._chat_input.pop(chat_id, None)
                thread_id = self.get_thread_for_chat(chat_id)
                if not thread_id:
                    await message.reply_text("No active session. Use /new or /resume.")
                    return
                title = text.strip()
                if not title:
                    await message.reply_text("Title cannot be empty.")
                    return
                self.set_thread_title(thread_id, title)
                try:
                    await self._codex.thread_set_name(thread_id, title)
                except Exception:
                    pass
                await message.reply_text(f"Renamed session to: {title}")
                await self._render_panel(chat_id, context.bot)
                return

        async with self._get_lock(chat_id):
            thread_id = await self.ensure_thread_for_chat(chat_id)

            try:
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            except Exception:
                pass

            placeholder = await message.reply_text("Received. Starting turn...")
            try:
                selected_effort = self.get_selected_effort_for_chat(chat_id)
                if selected_effort:
                    model_id = self._effective_model_id_for_chat(chat_id)
                    supported = self._supported_efforts_for_model(model_id)
                    if supported and selected_effort not in supported:
                        self.set_selected_effort_for_chat(chat_id, None)
                        selected_effort = None
                permission_profile = self._effective_permission_profile(chat_id)
                sandbox_type = permission_profile.get("sandbox_type")
                sandbox_override = sandbox_type if isinstance(sandbox_type, str) else None
                session = await self._codex.start_turn(
                    thread_id,
                    text,
                    model=self.get_selected_model_for_chat(chat_id),
                    effort=selected_effort,
                    sandbox_type=sandbox_override,
                    approval_policy=self._effective_approval_policy_for_chat(chat_id),
                    network_access=self._effective_network_access_for_chat(chat_id),
                )
            except Exception as e:
                await placeholder.edit_text(f"Failed to start turn: {e}")
                return
            self._active_turns[chat_id] = (thread_id, session.turn_id)
            try:
                await self._render_panel(chat_id, context.bot)
            except Exception:
                pass

            typing_stop = asyncio.Event()
            typing_task = asyncio.create_task(
                self._typing_pulse_loop(chat_id=chat_id, bot=context.bot, stop_event=typing_stop),
                name=f"typing-pulse:{chat_id}",
            )
            try:
                started_at = time.monotonic()
                status_text = "Turn started."
                spinner_idx = 0
                last_edit = 0.0
                last_sent = ""

                initial_text = self._build_live_turn_preview(
                    agent_text=session.agent_text,
                    status_text=status_text,
                    started_at=started_at,
                    frame_idx=spinner_idx,
                )
                spinner_idx += 1
                try:
                    await placeholder.edit_text(initial_text)
                    last_sent = initial_text
                    last_edit = time.monotonic()
                except BadRequest as e:
                    if "message is not modified" not in str(e).lower():
                        raise

                while not session.done.is_set():
                    try:
                        event = await asyncio.wait_for(session.events.get(), timeout=0.7)
                    except asyncio.TimeoutError:
                        event = None

                    now = time.monotonic()
                    should_render = False
                    if event is not None:
                        event_type = event.get("type")
                        if event_type in {"agent_delta", "agent_final"}:
                            current = event.get("text", "")
                            if isinstance(current, str) and current.strip():
                                status_text = "Streaming response..."
                            min_interval = 0.35 if event_type == "agent_final" else 0.8
                            should_render = now - last_edit >= min_interval
                        elif event_type == "progress":
                            progress_text = event.get("text", "")
                            if isinstance(progress_text, str) and progress_text.strip():
                                status_text = _truncate(progress_text, 140)
                            should_render = now - last_edit >= 0.6
                    else:
                        should_render = now - last_edit >= 2.0

                    if not should_render:
                        continue

                    preview = self._build_live_turn_preview(
                        agent_text=session.agent_text,
                        status_text=status_text,
                        started_at=started_at,
                        frame_idx=spinner_idx,
                    )
                    spinner_idx += 1
                    if preview == last_sent:
                        continue
                    try:
                        await placeholder.edit_text(preview)
                        last_edit = now
                        last_sent = preview
                    except BadRequest as e:
                        if "message is not modified" in str(e).lower():
                            continue

                final_text = session.agent_text.strip()
                if not final_text and session.error:
                    final_text = f"(Codex error) {session.error}"
                if not final_text:
                    final_text = "(No response.)"

                chunks = _chunk_text(final_text)
                html_chunks = [_markdown_to_telegram_html(chunk) for chunk in chunks]
                try:
                    await placeholder.edit_text(
                        html_chunks[0],
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                except Exception:
                    try:
                        await placeholder.edit_text(chunks[0])
                    except Exception:
                        await message.reply_text(chunks[0])

                for idx in range(1, len(chunks)):
                    html_chunk = html_chunks[idx]
                    plain_chunk = chunks[idx]
                    try:
                        await message.reply_text(
                            html_chunk,
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )
                    except Exception:
                        await message.reply_text(plain_chunk)
            finally:
                typing_stop.set()
                typing_task.cancel()
                await asyncio.gather(typing_task, return_exceptions=True)
                self._active_turns.pop(chat_id, None)
                try:
                    await self._render_panel(chat_id, context.bot)
                except Exception:
                    pass

