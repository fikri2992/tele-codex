from __future__ import annotations

import asyncio
import time
from typing import Any

from telegram import Bot, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from src.adapters.telegram.formatting import _markdown_to_telegram_html
from src.domain.models import QueuedTurn
from src.shared.utils import _as_clean_str, _chunk_text, _truncate

COMMIT_FAST_MODEL = "gpt-5.1-codex-mini"
COMMIT_FAST_EFFORT = "medium"


class TeleBotTurnsMixin:
    def _get_lock(self, chat_id: int) -> asyncio.Lock:
        lock = self._chat_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[chat_id] = lock
        return lock

    def _enqueue_turn(
        self,
        chat_id: int,
        text: str | None = None,
        *,
        reply_to_message_id: int | None = None,
        kind: str = "message",
        input_items: list[dict[str, Any]] | None = None,
        review_target: dict[str, Any] | None = None,
        front: bool = False,
    ) -> int:
        queue = self._queued_turns.setdefault(chat_id, [])
        item = QueuedTurn(
            kind=kind,
            text=text,
            input_items=input_items,
            review_target=review_target,
            reply_to_message_id=reply_to_message_id,
        )
        if front:
            queue.insert(0, item)
            return 1
        queue.append(item)
        return len(queue)

    def _dequeue_turn(self, chat_id: int) -> QueuedTurn | None:
        queue = self._queued_turns.get(chat_id)
        if not queue:
            return None
        item = queue.pop(0)
        if not queue:
            self._queued_turns.pop(chat_id, None)
        return item

    def _queued_turn_count(self, chat_id: int) -> int:
        queue = self._queued_turns.get(chat_id)
        if not queue:
            return 0
        return len(queue)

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

        queue_pos = self._enqueue_turn(
            chat_id,
            text,
            reply_to_message_id=message.message_id,
        )
        worker = self._queue_workers.get(chat_id)
        worker_running = worker is not None and not worker.done()

        if worker_running:
            try:
                await message.reply_text(
                    f"Queued (#{queue_pos}).",
                    disable_notification=True,
                )
            except Exception:
                pass
        else:
            self._queue_workers[chat_id] = self._create_queue_worker(chat_id, context.bot)

        try:
            await self._render_panel(chat_id, context.bot)
        except Exception:
            pass

    def _create_queue_worker(self, chat_id: int, bot: Bot) -> asyncio.Task[None]:
        return asyncio.create_task(
            self._run_turn_queue(chat_id, bot),
            name=f"turn-queue:{chat_id}",
        )

    def _build_commit_prompt(self, instruction: str | None) -> str:
        clean = " ".join((instruction or "").split()).strip()
        lines = [
            "Create exactly one git commit for the current repository changes.",
            "Inspect staged, unstaged, and untracked changes before committing.",
            "Use a concise, professional commit message.",
            "Do not push, do not create tags, and do not amend previous commits.",
            "If there is nothing to commit, explain that clearly and stop.",
        ]
        if clean:
            lines.append(f"Additional instruction from user: {clean}")
        lines.append("After completion, report: commit SHA, commit subject, and changed files count.")
        return "\n".join(lines)

    async def _resolve_commit_overrides(self, chat_id: int) -> tuple[str | None, str | None]:
        preferred_model = COMMIT_FAST_MODEL
        preferred_effort = COMMIT_FAST_EFFORT

        selected_model = self.get_selected_model_for_chat(chat_id)
        chosen_model: str | None = preferred_model
        chosen_effort: str | None = preferred_effort
        try:
            models = await self._refresh_models(force=False, max_age_s=300.0)
            known_ids = {_as_clean_str(item.get("id")) for item in models if isinstance(item, dict)}
            known_ids.discard(None)
            if known_ids and preferred_model not in known_ids:
                chosen_model = selected_model
        except Exception:
            chosen_model = selected_model

        target_model = chosen_model or self._effective_model_id_for_chat(chat_id)
        supported = self._supported_efforts_for_model(target_model)
        if supported and preferred_effort not in supported:
            fallback_effort, _source = self._effective_effort_summary(chat_id, target_model)
            chosen_effort = fallback_effort
        return (chosen_model, chosen_effort)

    async def _run_turn_queue(self, chat_id: int, bot: Bot) -> None:
        current = asyncio.current_task()
        try:
            while True:
                queued = self._dequeue_turn(chat_id)
                if queued is None:
                    break
                try:
                    await self._run_single_turn(chat_id, queued, bot)
                except Exception as e:
                    try:
                        await self._send_turn_error_card(
                            chat_id=chat_id,
                            bot=bot,
                            queued=queued,
                            error_text=str(e),
                            prefix="Queued turn failed.",
                        )
                    except Exception:
                        pass
        finally:
            existing = self._queue_workers.get(chat_id)
            if existing is current:
                self._queue_workers.pop(chat_id, None)
            if self._queued_turn_count(chat_id) > 0 and chat_id not in self._queue_workers:
                self._queue_workers[chat_id] = self._create_queue_worker(chat_id, bot)

    async def _run_single_turn(self, chat_id: int, queued: QueuedTurn, bot: Bot) -> None:
        async with self._get_lock(chat_id):
            thread_id = await self.ensure_thread_for_chat(chat_id)
            self._ensure_thread_subtitle(thread_id, queued)

            try:
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            except Exception:
                pass

            placeholder_kwargs: dict[str, object] = {
                "chat_id": chat_id,
                "text": (
                    "Review queued. Starting review..."
                    if queued.kind == "review"
                    else (
                        "Commit queued. Preparing commit..."
                        if queued.kind == "commit"
                        else (
                        "Image received. Starting turn..."
                        if self._queue_preview(queued).startswith("[image]")
                        else "Received. Starting turn..."
                        )
                    )
                ),
                "disable_notification": True,
            }
            if queued.reply_to_message_id is not None:
                placeholder_kwargs["reply_to_message_id"] = queued.reply_to_message_id
                placeholder_kwargs["allow_sending_without_reply"] = True
            placeholder = await bot.send_message(**placeholder_kwargs)
            try:
                if queued.kind == "review":
                    target = queued.review_target if isinstance(queued.review_target, dict) else None
                    session = await self._codex.start_review(
                        thread_id,
                        target=target,
                        delivery="inline",
                    )
                elif queued.kind == "commit":
                    commit_prompt = self._build_commit_prompt(queued.text)
                    commit_model, commit_effort = await self._resolve_commit_overrides(chat_id)
                    permission_profile = self._effective_permission_profile(chat_id)
                    sandbox_type = permission_profile.get("sandbox_type")
                    sandbox_override = sandbox_type if isinstance(sandbox_type, str) else None
                    session = await self._codex.start_turn_inputs(
                        thread_id,
                        [{"type": "text", "text": commit_prompt}],
                        model=commit_model,
                        effort=commit_effort,
                        sandbox_type=sandbox_override,
                        approval_policy=self._effective_approval_policy_for_chat(chat_id),
                        network_access=self._effective_network_access_for_chat(chat_id),
                    )
                else:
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
                    turn_inputs = queued.input_items if isinstance(queued.input_items, list) else None
                    if not turn_inputs:
                        text = (queued.text or "").strip()
                        if not text:
                            return
                        turn_inputs = [{"type": "text", "text": text}]
                    session = await self._codex.start_turn_inputs(
                        thread_id,
                        turn_inputs,
                        model=self.get_selected_model_for_chat(chat_id),
                        effort=selected_effort,
                        sandbox_type=sandbox_override,
                        approval_policy=self._effective_approval_policy_for_chat(chat_id),
                        network_access=self._effective_network_access_for_chat(chat_id),
                    )
            except Exception as e:
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=placeholder.message_id)
                except Exception:
                    pass
                await self._send_turn_error_card(
                    chat_id=chat_id,
                    bot=bot,
                    queued=queued,
                    error_text=str(e),
                    prefix=(
                        "Failed to start review."
                        if queued.kind == "review"
                        else ("Failed to start commit." if queued.kind == "commit" else "Failed to start turn.")
                    ),
                )
                return
            self._active_turns[chat_id] = (session.thread_id, session.turn_id)
            active_kind = getattr(self, "_active_turn_kind_by_chat", None)
            if not isinstance(active_kind, dict):
                active_kind = {}
                setattr(self, "_active_turn_kind_by_chat", active_kind)
            active_kind[chat_id] = queued.kind
            try:
                await self._render_panel(chat_id, bot)
            except Exception:
                pass

            typing_stop = asyncio.Event()
            typing_task = asyncio.create_task(
                self._typing_pulse_loop(chat_id=chat_id, bot=bot, stop_event=typing_stop),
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
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=placeholder.message_id,
                        text=initial_text,
                    )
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
                        await bot.edit_message_text(
                            chat_id=chat_id,
                            message_id=placeholder.message_id,
                            text=preview,
                        )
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
                placeholder_removed = False
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=placeholder.message_id)
                    placeholder_removed = True
                except Exception:
                    pass

                if placeholder_removed:
                    try:
                        first_kwargs: dict[str, object] = {
                            "chat_id": chat_id,
                            "text": html_chunks[0],
                            "parse_mode": ParseMode.HTML,
                            "disable_web_page_preview": True,
                        }
                        if queued.reply_to_message_id is not None:
                            first_kwargs["reply_to_message_id"] = queued.reply_to_message_id
                            first_kwargs["allow_sending_without_reply"] = True
                        await bot.send_message(**first_kwargs)
                    except Exception:
                        first_plain_kwargs: dict[str, object] = {
                            "chat_id": chat_id,
                            "text": chunks[0],
                        }
                        if queued.reply_to_message_id is not None:
                            first_plain_kwargs["reply_to_message_id"] = queued.reply_to_message_id
                            first_plain_kwargs["allow_sending_without_reply"] = True
                        await bot.send_message(**first_plain_kwargs)
                else:
                    try:
                        await bot.edit_message_text(
                            chat_id=chat_id,
                            message_id=placeholder.message_id,
                            text=html_chunks[0],
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )
                    except Exception:
                        try:
                            await bot.edit_message_text(
                                chat_id=chat_id,
                                message_id=placeholder.message_id,
                                text=chunks[0],
                            )
                        except Exception:
                            try:
                                first_kwargs = {
                                    "chat_id": chat_id,
                                    "text": html_chunks[0],
                                    "parse_mode": ParseMode.HTML,
                                    "disable_web_page_preview": True,
                                }
                                if queued.reply_to_message_id is not None:
                                    first_kwargs["reply_to_message_id"] = queued.reply_to_message_id
                                    first_kwargs["allow_sending_without_reply"] = True
                                await bot.send_message(**first_kwargs)
                            except Exception:
                                first_plain_kwargs = {
                                    "chat_id": chat_id,
                                    "text": chunks[0],
                                }
                                if queued.reply_to_message_id is not None:
                                    first_plain_kwargs["reply_to_message_id"] = queued.reply_to_message_id
                                    first_plain_kwargs["allow_sending_without_reply"] = True
                                await bot.send_message(**first_plain_kwargs)

                for idx in range(1, len(chunks)):
                    html_chunk = html_chunks[idx]
                    plain_chunk = chunks[idx]
                    try:
                        await bot.send_message(
                            chat_id=chat_id,
                            text=html_chunk,
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                            disable_notification=True,
                        )
                    except Exception:
                        await bot.send_message(
                            chat_id=chat_id,
                            text=plain_chunk,
                            disable_notification=True,
                        )
            finally:
                typing_stop.set()
                typing_task.cancel()
                await asyncio.gather(typing_task, return_exceptions=True)
                self._active_turns.pop(chat_id, None)
                active_kind = getattr(self, "_active_turn_kind_by_chat", None)
                if isinstance(active_kind, dict):
                    active_kind.pop(chat_id, None)
                try:
                    await self._render_panel(chat_id, bot)
                except Exception:
                    pass

