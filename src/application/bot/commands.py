from __future__ import annotations

from datetime import datetime

from telegram import Update
from telegram.ext import ContextTypes

from src.domain.constants import PERMISSION_PROFILES
from src.domain.models import ChatInputState, ResumePickerState
from src.shared.utils import _as_clean_str, _truncate


class TeleBotCommandsMixin:
    async def handle_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.effective_message.reply_text(
            "Tele-Codex commands:\n"
            "/new [title] - start a fresh session\n"
            "/resume - pick a Codex session for this repo\n"
            "/rename [title] - rename current session\n"
            "/approval [read_only|default|full_access|reset] - set permission profile\n"
            "/model [id|default] - select model + thinking level for this chat\n"
            "/queue - show queued messages/reviews/commits for this chat\n"
            "/review [branch <name>|commit <sha>|custom <instructions>] - run code review\n"
            "/commit [instructions] - draft message with fast model, then commit locally\n"
            "/panel - show session panel\n"
            "/thread - show current thread id\n"
            "/status [full] - show bot + Codex status\n"
            "/stop - interrupt the active turn\n"
            "/cancel - cancel an active prompt\n"
            "/help - show this message\n"
            "Tip: send a photo/image (with optional caption) to prompt with image context."
        )

    async def handle_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return
        chat_id = update.effective_chat.id
        if chat_id in self._active_turns:
            await update.effective_message.reply_text("A turn is currently running. Use /stop first.")
            return
        title = " ".join(context.args).strip() if getattr(context, "args", None) else ""
        if not title:
            title = datetime.now().strftime("%Y-%m-%d %H:%M")
        async with self._get_lock(chat_id):
            thread_id = await self.new_thread_for_chat(chat_id)
            self.set_thread_title(thread_id, title)
            try:
                await self._codex.thread_set_name(thread_id, title)
            except Exception:
                pass

        await update.effective_message.reply_text(f"Started new session: {title}")
        await self._render_panel(chat_id, context.bot)

    async def handle_rename(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        thread_id = self.get_thread_for_chat(chat_id)
        if not thread_id:
            await update.effective_message.reply_text("No active session. Use /new or /resume.")
            return

        title = " ".join(context.args).strip() if getattr(context, "args", None) else ""
        if not title:
            self._chat_input[chat_id] = ChatInputState(kind="rename", message_id=None)
            await update.effective_message.reply_text("Send the new session title as your next message.\n\nUse /cancel to abort.")
            return

        self.set_thread_title(thread_id, title)
        try:
            await self._codex.thread_set_name(thread_id, title)
        except Exception:
            pass
        await update.effective_message.reply_text(f"Renamed session to: {title}")
        await self._render_panel(chat_id, context.bot)

    async def handle_model(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        raw = " ".join(context.args).strip() if getattr(context, "args", None) else ""
        if raw:
            if raw.lower() in {"default", "clear", "none", "auto"}:
                self.set_selected_model_for_chat(chat_id, None)
                model_id = self._effective_model_id_for_chat(chat_id)
                selected_effort = self.get_selected_effort_for_chat(chat_id)
                supported = self._supported_efforts_for_model(model_id)
                if selected_effort and supported and selected_effort not in supported:
                    self.set_selected_effort_for_chat(chat_id, None)
                await update.effective_message.reply_text("Model reset. Using app default.")
                await self._render_panel(chat_id, context.bot)
                return

            models = await self._refresh_models(force=True, max_age_s=0.0)
            known_ids = {_as_clean_str(m.get("id")) for m in models if isinstance(m, dict)}
            known_ids.discard(None)
            if known_ids and raw not in known_ids:
                await update.effective_message.reply_text(
                    f"Unknown model: {raw}\nUse /model to choose from available models."
                )
                await self._render_model_picker(chat_id, context.bot, reply_to=update.effective_message)
                return

            self.set_selected_model_for_chat(chat_id, raw)
            selected_effort = self.get_selected_effort_for_chat(chat_id)
            supported = self._supported_efforts_for_model(raw)
            if selected_effort and supported and selected_effort not in supported:
                self.set_selected_effort_for_chat(chat_id, None)
                await update.effective_message.reply_text(
                    f"Model selected: {raw}\nThinking level reset to default (not supported by this model)."
                )
            else:
                await update.effective_message.reply_text(f"Model selected: {raw}")
            await self._render_panel(chat_id, context.bot)
            return

        await self._render_model_picker(chat_id, context.bot, reply_to=update.effective_message)

    async def handle_approval(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        raw = " ".join(context.args).strip().lower() if getattr(context, "args", None) else ""
        if raw:
            if raw in {"reset", "clear", "auto"}:
                self.set_selected_permission_profile_for_chat(chat_id, None)
                _key, label, source = self._permission_profile_status(chat_id)
                await update.effective_message.reply_text(f"Permission profile reset: {label} ({source})")
                await self._render_panel(chat_id, context.bot)
                return

            alias = {
                "read": "read_only",
                "read-only": "read_only",
                "readonly": "read_only",
                "read_only": "read_only",
                "default": "default",
                "standard": "default",
                "full": "full_access",
                "full-access": "full_access",
                "full_access": "full_access",
            }
            choice = alias.get(raw)
            if choice is None or choice not in PERMISSION_PROFILES:
                await update.effective_message.reply_text(
                    "Unknown approval profile.\nUse /approval, /approval read_only, /approval default, /approval full_access."
                )
                await self._render_approval_picker(chat_id, context.bot, reply_to=update.effective_message)
                return
            self.set_selected_permission_profile_for_chat(chat_id, choice)
            _key, label, source = self._permission_profile_status(chat_id)
            await update.effective_message.reply_text(f"Permission profile set: {label} ({source})")
            await self._render_panel(chat_id, context.bot)
            return

        await self._render_approval_picker(chat_id, context.bot, reply_to=update.effective_message)

    async def handle_thread(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return
        chat_id = update.effective_chat.id
        thread_id = self.get_thread_for_chat(chat_id)
        await update.effective_message.reply_text(thread_id or "No thread yet. Send a message or use /new.")

    async def handle_queue(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return
        chat_id = update.effective_chat.id
        await update.effective_message.reply_text(self._build_queue_summary(chat_id))

    async def handle_review(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        args = context.args if getattr(context, "args", None) else []

        target: dict[str, str]
        label: str
        if not args:
            target = {"type": "uncommittedChanges"}
            label = "uncommitted changes"
        else:
            mode = args[0].strip().lower()
            rest = " ".join(args[1:]).strip()
            if mode in {"branch", "base"}:
                if not rest:
                    await update.effective_message.reply_text("Usage: /review branch <name>")
                    return
                target = {"type": "baseBranch", "branch": rest}
                label = f"branch {rest}"
            elif mode == "commit":
                if not rest:
                    await update.effective_message.reply_text("Usage: /review commit <sha>")
                    return
                target = {"type": "commit", "sha": rest}
                label = f"commit {rest}"
            elif mode == "custom":
                if not rest:
                    await update.effective_message.reply_text("Usage: /review custom <instructions>")
                    return
                target = {"type": "custom", "instructions": rest}
                label = "custom instructions"
            elif len(args) == 1:
                target = {"type": "baseBranch", "branch": mode}
                label = f"branch {mode}"
            else:
                await update.effective_message.reply_text(
                    "Usage:\n"
                    "/review\n"
                    "/review branch <name>\n"
                    "/review commit <sha>\n"
                    "/review custom <instructions>"
                )
                return

        queue_pos = self._enqueue_turn(
            chat_id,
            kind="review",
            review_target=target,
            reply_to_message_id=update.effective_message.message_id,
        )
        worker = self._queue_workers.get(chat_id)
        worker_running = worker is not None and not worker.done()
        if worker_running:
            await update.effective_message.reply_text(
                f"Review queued (#{queue_pos}): {label}",
                disable_notification=True,
            )
        else:
            self._queue_workers[chat_id] = self._create_queue_worker(chat_id, context.bot)

        try:
            await self._render_panel(chat_id, context.bot)
        except Exception:
            pass

    async def handle_commit(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        raw_instruction = " ".join(context.args).strip() if getattr(context, "args", None) else ""
        instruction = " ".join(raw_instruction.split())
        label = _truncate(instruction, 72) if instruction else "current changes"

        queue_pos = self._enqueue_turn(
            chat_id,
            text=instruction or None,
            kind="commit",
            reply_to_message_id=update.effective_message.message_id,
        )
        worker = self._queue_workers.get(chat_id)
        worker_running = worker is not None and not worker.done()
        if worker_running:
            await update.effective_message.reply_text(
                f"Commit queued (#{queue_pos}): {label}",
                disable_notification=True,
            )
        else:
            self._queue_workers[chat_id] = self._create_queue_worker(chat_id, context.bot)

        try:
            await self._render_panel(chat_id, context.bot)
        except Exception:
            pass

    async def handle_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        state = self._chat_input.pop(chat_id, None)
        if state is None:
            await update.effective_message.reply_text("Nothing to cancel.")
            return

        await update.effective_message.reply_text("Cancelled.")
        if state.kind == "resume_search" and state.message_id is not None:
            picker = self._resume_picker.get(chat_id)
            if picker is not None:
                picker.message_id = state.message_id
                await self._render_resume_picker(chat_id, context.bot, edit_message_id=state.message_id)

    async def handle_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        if chat_id in self._active_turns:
            await update.effective_message.reply_text("A turn is currently running. Use /stop first.")
            return
        query = " ".join(context.args).strip() if getattr(context, "args", None) else ""
        picker = self._resume_picker.get(chat_id)
        if picker is None:
            picker = ResumePickerState(mode="active")
            self._resume_picker[chat_id] = picker
        if query:
            picker.query = query
            picker.page = 0

        loading = await update.effective_message.reply_text("Loading sessions...")
        try:
            await self._render_resume_picker(chat_id, context.bot, edit_message_id=loading.message_id)
        except Exception as e:
            await loading.edit_text(f"Failed to load sessions: {_truncate(str(e), 120)}")

    async def handle_panel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return
        chat_id = update.effective_chat.id
        await self._render_panel(chat_id, context.bot, reply_to=update.effective_message)


    async def handle_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        raw = " ".join(context.args).strip().lower() if getattr(context, "args", None) else ""
        verbose = False
        if raw:
            if raw in {"full", "debug", "verbose", "detailed"}:
                verbose = True
            else:
                await update.effective_message.reply_text("Usage: /status [full]")
                return
        status_text = await self._build_status_text(chat_id, verbose=verbose)
        await update.effective_message.reply_text(status_text)

    async def handle_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        active = self._active_turns.get(chat_id)
        if not active:
            await update.effective_message.reply_text("No active turn.")
            return
        thread_id, turn_id = active
        try:
            await self._codex.turn_interrupt(thread_id, turn_id)
        except Exception as e:
            await update.effective_message.reply_text(f"Failed to stop: {e}")
            return
        await update.effective_message.reply_text("Stop requested.")
