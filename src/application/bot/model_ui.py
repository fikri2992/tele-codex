from __future__ import annotations

from typing import Any

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from src.shared.utils import _as_clean_str, _truncate


class TeleBotModelUIMixin:
    def _thinking_status(self, chat_id: int, model_id: str | None) -> tuple[str, str | None]:
        selected_effort = self.get_selected_effort_for_chat(chat_id)
        if selected_effort:
            return (selected_effort, "Manual override")

        effort, source = self._effective_effort_summary(chat_id, model_id)
        if effort and source in {"app default", "model default"}:
            return ("Auto", f"Using {source}: {effort}")
        if effort and source not in {"default"}:
            return ("Auto", f"Using {source}: {effort}")
        return ("Auto", None)

    async def _render_model_picker(
        self,
        chat_id: int,
        bot: Bot,
        *,
        reply_to: Any | None = None,
        edit_message_id: int | None = None,
        step: str = "model",
    ) -> None:
        try:
            await self._refresh_app_config(force=False, max_age_s=60.0)
        except Exception:
            pass

        if step not in {"model", "think"}:
            step = "model"

        models = await self._refresh_models(force=False, max_age_s=120.0)
        selected_model = self.get_selected_model_for_chat(chat_id)
        selected_effort = self.get_selected_effort_for_chat(chat_id)
        current_model, _sandbox, _approval, _source, _current_effort, _effort_source = self._turn_config_summary(chat_id)
        current_model_id = self._effective_model_id_for_chat(chat_id)
        thinking_label, thinking_detail = self._thinking_status(chat_id, current_model_id)
        supported_efforts = self._supported_efforts_for_model(current_model_id)

        lines: list[str] = []
        keyboard: list[list[InlineKeyboardButton]] = []

        if step == "model":
            lines.extend(
                [
                    "Model setup (1/2)",
                    f"Current: {current_model} | Thinking: {thinking_label}",
                ]
            )
            if thinking_detail:
                lines.append(thinking_detail)
            lines.extend(["", "Choose a model to continue."])

            default_label = "Use app default"
            if selected_model is None:
                default_label = f"[x] {default_label}"
            keyboard.append([InlineKeyboardButton(default_label, callback_data="u:model:set_default")])

            for item in models[:20]:
                if not isinstance(item, dict):
                    continue
                model_id = _as_clean_str(item.get("id"))
                if model_id is None:
                    continue

                display = _as_clean_str(item.get("displayName")) or model_id
                label = f"[x] {display}" if model_id == selected_model else display

                callback_data = f"u:model:set:{model_id}"
                if len(callback_data) > 64:
                    continue
                keyboard.append([InlineKeyboardButton(_truncate(label, 60), callback_data=callback_data)])

            keyboard.append(
                [
                    InlineKeyboardButton("Continue: Thinking", callback_data="u:model:to_think"),
                    InlineKeyboardButton("Close", callback_data="u:model:close"),
                ]
            )
        else:
            lines.extend(
                [
                    "Thinking setup (2/2)",
                    f"Current: {current_model} | Thinking: {thinking_label}",
                ]
            )
            if thinking_detail:
                lines.append(thinking_detail)
            lines.extend(["", "Choose reasoning effort for this model."])

            if not supported_efforts:
                supported_efforts = ["low", "medium", "high", "xhigh"]

            auto_label = "[x] Auto" if selected_effort is None else "Auto"
            keyboard.append([InlineKeyboardButton(auto_label, callback_data="u:model:effort_default")])

            effort_row: list[InlineKeyboardButton] = []
            for effort in supported_efforts:
                cb = f"u:model:effort:{effort}"
                if len(cb) > 64:
                    continue
                label = f"[x] {effort}" if effort == selected_effort else effort
                effort_row.append(InlineKeyboardButton(label, callback_data=cb))
                if len(effort_row) == 3:
                    keyboard.append(effort_row)
                    effort_row = []
            if effort_row:
                keyboard.append(effort_row)

            keyboard.append(
                [
                    InlineKeyboardButton("Back to models", callback_data="u:model:to_model"),
                    InlineKeyboardButton("Apply", callback_data="u:model:apply"),
                ]
            )
            keyboard.append([InlineKeyboardButton("Close", callback_data="u:model:close")])

        text = "\n".join(lines)
        markup = InlineKeyboardMarkup(keyboard)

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
            return
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
