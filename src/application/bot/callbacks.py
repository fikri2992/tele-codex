from __future__ import annotations

from datetime import datetime

from telegram import Update
from telegram.ext import ContextTypes

from src.domain.constants import KNOWN_REASONING_EFFORTS, PERMISSION_PROFILES
from src.domain.models import ChatInputState, QueuedTurn, ResumePickerState
from src.shared.utils import _truncate


class TeleBotCallbacksMixin:
    async def handle_ui_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        if not self._is_allowed(update):
            await query.answer("Unauthorized.", show_alert=True)
            return

        data = query.data or ""
        if not data.startswith("u:"):
            return

        chat_id = query.message.chat_id if query.message else update.effective_chat.id
        picker = self._resume_picker.get(chat_id)

        parts = data.split(":")
        # u:resume:<action>[:...]
        if len(parts) < 3:
            await query.answer()
            return
        _, scope, action, *rest = parts

        if scope == "panel":
            await query.answer()
            if query.message is None:
                return
            if action in {"new", "resume"} and chat_id in self._active_turns:
                await query.message.reply_text("A turn is currently running. Use Stop first.")
                return

            if action == "refresh":
                await self._render_panel(chat_id, context.bot, edit_message_id=query.message.message_id)
                return

            if action == "queue":
                await self._render_queue_manager(chat_id, context.bot, reply_to=query.message)
                return

            if action == "pin":
                try:
                    await context.bot.pin_chat_message(
                        chat_id=chat_id,
                        message_id=query.message.message_id,
                        disable_notification=True,
                    )
                    await query.message.reply_text("Pinned session panel.")
                except Exception as e:
                    await query.message.reply_text(f"Pin failed: {e}")
                return

            if action == "resume":
                loading = await query.message.reply_text("Loading sessions...")
                try:
                    await self._render_resume_picker(chat_id, context.bot, edit_message_id=loading.message_id)
                except Exception as e:
                    await loading.edit_text(f"Failed to load sessions: {_truncate(str(e), 120)}")
                return

            if action == "model":
                await self._render_model_picker(chat_id, context.bot, reply_to=query.message)
                return

            if action == "approval":
                await self._render_approval_picker(chat_id, context.bot, reply_to=query.message)
                return

            if action == "new":
                title = datetime.now().strftime("%Y-%m-%d %H:%M")
                async with self._get_lock(chat_id):
                    thread_id = await self.new_thread_for_chat(chat_id)
                    self.set_thread_title(thread_id, title)
                    try:
                        await self._codex.thread_set_name(thread_id, title)
                    except Exception:
                        pass
                await self._render_panel(chat_id, context.bot, edit_message_id=query.message.message_id)
                await query.message.reply_text(f"Started new session: {title}")
                return

            if action == "rename":
                self._chat_input[chat_id] = ChatInputState(kind="rename", message_id=None)
                await query.message.reply_text(
                    "Send the new session title as your next message.\n\nUse /cancel to abort."
                )
                return

            if action == "status":
                status_text = await self._build_status_text(chat_id)
                await query.message.reply_text(status_text)
                return

            if action == "stop":
                active = self._active_turns.get(chat_id)
                if not active:
                    await query.message.reply_text("No active turn.")
                    return
                thread_id, turn_id = active
                try:
                    await self._codex.turn_interrupt(thread_id, turn_id)
                    await query.message.reply_text("Stop requested.")
                except Exception as e:
                    await query.message.reply_text(f"Failed to stop: {e}")
                return

            return

        if scope == "queue":
            if query.message is None:
                return

            if action == "refresh":
                await query.answer()
                await self._render_queue_manager(chat_id, context.bot, edit_message_id=query.message.message_id)
                return

            if action == "run":
                if chat_id in self._active_turns:
                    await query.answer("A turn is already running.", show_alert=True)
                elif self._queued_turn_count(chat_id) == 0:
                    await query.answer("Queue is empty.", show_alert=True)
                else:
                    worker = self._queue_workers.get(chat_id)
                    if worker is None or worker.done():
                        self._queue_workers[chat_id] = self._create_queue_worker(chat_id, context.bot)
                    await query.answer("Started next queued item.")
                await self._render_queue_manager(chat_id, context.bot, edit_message_id=query.message.message_id)
                await self._render_panel(chat_id, context.bot)
                return

            if action == "drop":
                dropped = self._dequeue_turn(chat_id)
                if dropped is None:
                    await query.answer("Queue is empty.", show_alert=True)
                else:
                    await query.answer("Dropped next queued item.")
                await self._render_queue_manager(chat_id, context.bot, edit_message_id=query.message.message_id)
                await self._render_panel(chat_id, context.bot)
                return

            if action == "clear":
                pending = self._queued_turn_count(chat_id)
                self._queued_turns.pop(chat_id, None)
                await query.answer(f"Cleared {pending} queued item(s).")
                await self._render_queue_manager(chat_id, context.bot, edit_message_id=query.message.message_id)
                await self._render_panel(chat_id, context.bot)
                return

            if action == "close":
                await query.answer()
                try:
                    await query.message.delete()
                except Exception:
                    try:
                        await query.edit_message_text("Closed.")
                    except Exception:
                        pass
                return

            return

        if scope == "error":
            if query.message is None:
                return

            if action == "close":
                await query.answer()
                try:
                    await query.message.delete()
                except Exception:
                    try:
                        await query.edit_message_text("Closed.")
                    except Exception:
                        pass
                return

            if not rest:
                await query.answer("Missing retry token.", show_alert=True)
                return
            token = ":".join(rest).strip()
            entry = self._peek_retry_item(token)
            if entry is None:
                await query.answer("Retry token expired.", show_alert=True)
                return
            if entry.get("chat_id") != chat_id:
                await query.answer("This retry token belongs to another chat.", show_alert=True)
                return

            if action == "detail":
                await query.answer("Details sent.")
                detail = str(entry.get("error") or "Unknown error")
                await query.message.reply_text(f"Error details:\n{_truncate(detail, 1500)}")
                return

            if action == "retry":
                consumed = self._pop_retry_item(token)
                if consumed is None:
                    await query.answer("Retry token expired.", show_alert=True)
                    return
                item = consumed.get("item")
                if not isinstance(item, QueuedTurn):
                    await query.answer("Retry payload unavailable.", show_alert=True)
                    return
                queue_pos = self._enqueue_turn(
                    chat_id,
                    text=item.text,
                    kind=item.kind,
                    input_items=item.input_items,
                    review_target=item.review_target,
                    reply_to_message_id=item.reply_to_message_id,
                    front=True,
                )
                worker = self._queue_workers.get(chat_id)
                if worker is None or worker.done():
                    self._queue_workers[chat_id] = self._create_queue_worker(chat_id, context.bot)
                await query.answer("Retry queued.")
                await query.message.reply_text(f"Retry queued (#{queue_pos}).", disable_notification=True)
                await self._render_panel(chat_id, context.bot)
                try:
                    await query.message.delete()
                except Exception:
                    pass
                return

            return

        if scope == "approval":
            await query.answer()
            if query.message is None:
                return

            if action == "set" and rest:
                profile_key = ":".join(rest).strip().lower()
                if profile_key not in PERMISSION_PROFILES:
                    await query.answer("Unknown profile.", show_alert=True)
                    return
                self.set_selected_permission_profile_for_chat(chat_id, profile_key)
                _key, label, _source = self._permission_profile_status(chat_id)
                await self._render_approval_picker(chat_id, context.bot, edit_message_id=query.message.message_id)
                await self._render_panel(chat_id, context.bot)
                await query.answer(f"Set to {label}")
                return

            if action == "set_default":
                self.set_selected_permission_profile_for_chat(chat_id, None)
                await self._render_approval_picker(chat_id, context.bot, edit_message_id=query.message.message_id)
                await self._render_panel(chat_id, context.bot)
                await query.answer("Using default profile")
                return

            if action == "refresh":
                await self._render_approval_picker(chat_id, context.bot, edit_message_id=query.message.message_id)
                return

            if action == "close":
                try:
                    await query.message.delete()
                except Exception:
                    try:
                        await query.edit_message_text("Closed.")
                    except Exception:
                        pass
                return

            return

        if scope == "model":
            await query.answer()
            if query.message is None:
                return

            if action == "to_model":
                await self._render_model_picker(
                    chat_id, context.bot, edit_message_id=query.message.message_id, step="model"
                )
                return

            if action == "to_think":
                await self._render_model_picker(
                    chat_id, context.bot, edit_message_id=query.message.message_id, step="think"
                )
                return

            if action == "set_default":
                self.set_selected_model_for_chat(chat_id, None)
                model_id = self._effective_model_id_for_chat(chat_id)
                selected_effort = self.get_selected_effort_for_chat(chat_id)
                supported = self._supported_efforts_for_model(model_id)
                if selected_effort and supported and selected_effort not in supported:
                    self.set_selected_effort_for_chat(chat_id, None)
                await self._render_model_picker(
                    chat_id, context.bot, edit_message_id=query.message.message_id, step="think"
                )
                await self._render_panel(chat_id, context.bot)
                return

            if action == "set" and rest:
                model = ":".join(rest).strip()
                if not model:
                    return
                self.set_selected_model_for_chat(chat_id, model)
                selected_effort = self.get_selected_effort_for_chat(chat_id)
                supported = self._supported_efforts_for_model(model)
                if selected_effort and supported and selected_effort not in supported:
                    self.set_selected_effort_for_chat(chat_id, None)
                await self._render_model_picker(
                    chat_id, context.bot, edit_message_id=query.message.message_id, step="think"
                )
                await self._render_panel(chat_id, context.bot)
                return

            if action == "effort_default":
                self.set_selected_effort_for_chat(chat_id, None)
                await self._render_model_picker(
                    chat_id, context.bot, edit_message_id=query.message.message_id, step="think"
                )
                await self._render_panel(chat_id, context.bot)
                return

            if action == "effort" and rest:
                effort = rest[0].strip().lower()
                if not effort:
                    return
                if effort not in KNOWN_REASONING_EFFORTS:
                    await query.answer("Unknown thinking level.", show_alert=True)
                    return
                model_id = self._effective_model_id_for_chat(chat_id)
                supported = self._supported_efforts_for_model(model_id)
                if supported and effort not in supported:
                    await query.answer("Not supported by current model.", show_alert=True)
                    return
                self.set_selected_effort_for_chat(chat_id, effort)
                await self._render_model_picker(
                    chat_id, context.bot, edit_message_id=query.message.message_id, step="think"
                )
                await self._render_panel(chat_id, context.bot)
                return

            if action == "refresh_model":
                await self._render_model_picker(
                    chat_id, context.bot, edit_message_id=query.message.message_id, step="model"
                )
                return

            if action == "refresh_think":
                await self._render_model_picker(
                    chat_id, context.bot, edit_message_id=query.message.message_id, step="think"
                )
                return

            if action == "refresh":
                await self._render_model_picker(
                    chat_id, context.bot, edit_message_id=query.message.message_id, step="model"
                )
                return

            if action in {"apply", "save_close"}:
                model, _sandbox, _approval, _model_source, _effort, _effort_source = self._turn_config_summary(chat_id)
                model_id = self._effective_model_id_for_chat(chat_id)
                thinking_label, thinking_detail = self._thinking_status(chat_id, model_id)
                confirm_lines = [f"Applied: {model} | Thinking: {thinking_label}"]
                if thinking_detail:
                    confirm_lines.append(thinking_detail)
                try:
                    await query.message.delete()
                except Exception:
                    try:
                        await query.edit_message_text("Applied.")
                    except Exception:
                        pass
                await query.message.reply_text("\n".join(confirm_lines))
                await self._render_panel(chat_id, context.bot)
                return

            if action == "close":
                try:
                    await query.message.delete()
                except Exception:
                    try:
                        await query.edit_message_text("Closed.")
                    except Exception:
                        pass
                return
            return

        if scope != "resume":
            await query.answer()
            return
        if picker is None:
            picker = ResumePickerState(mode="active")
            self._resume_picker[chat_id] = picker

        picker.message_id = query.message.message_id if query.message else picker.message_id

        if action == "select" and rest:
            thread_id = rest[0]
            if chat_id in self._active_turns:
                await query.answer("A turn is currently running. Use Stop first.", show_alert=True)
                return
            await query.answer("Resuming...")
            try:
                await self._codex.ensure_thread(thread_id)
            except Exception as e:
                await query.edit_message_text(f"Failed to resume session: {e}")
                return
            self.set_thread_for_chat(chat_id, thread_id)
            await self._render_panel(chat_id, context.bot)
            title = self.get_thread_title(thread_id)
            if not title:
                cached = self._thread_cache.get(thread_id) or {}
                title = self._thread_display_title(cached) if isinstance(cached, dict) else None
            title_txt = title or "Session resumed."
            await query.edit_message_text(f"Resumed: {title_txt}")
            return

        if action in {"prev", "next"}:
            await query.answer()
            picker.page = max(0, picker.page - 1) if action == "prev" else picker.page + 1
            await self._render_resume_picker(chat_id, context.bot, edit_message_id=picker.message_id)
            return

        if action == "mode":
            await query.answer()
            picker.page = 0
            picker.mode = {"active": "archived", "archived": "all", "all": "active"}.get(picker.mode, "active")
            await self._render_resume_picker(chat_id, context.bot, edit_message_id=picker.message_id)
            return

        if action == "refresh":
            await query.answer()
            await self._render_resume_picker(chat_id, context.bot, edit_message_id=picker.message_id)
            return

        if action == "clear":
            await query.answer()
            picker.query = ""
            picker.page = 0
            await self._render_resume_picker(chat_id, context.bot, edit_message_id=picker.message_id)
            return

        if action == "search":
            await query.answer()
            self._chat_input[chat_id] = ChatInputState(kind="resume_search", message_id=picker.message_id)
            await query.edit_message_text(
                "Send a search query as your next message.\n\nUse /cancel to abort."
            )
            return

        if action == "close":
            await query.answer()
            try:
                await query.message.delete()
            except Exception:
                try:
                    await query.edit_message_text("Closed.")
                except Exception:
                    pass
            return

        await query.answer()

