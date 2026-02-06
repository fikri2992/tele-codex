from __future__ import annotations

from typing import Any

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from src.domain.constants import DEFAULT_PERMISSION_PROFILE, PERMISSION_PROFILES


class TeleBotApprovalUIMixin:
    async def _render_approval_picker(
        self,
        chat_id: int,
        bot: Bot,
        *,
        reply_to: Any | None = None,
        edit_message_id: int | None = None,
    ) -> None:
        key, label, source = self._permission_profile_status(chat_id)
        sandbox = self._effective_sandbox_mode_for_chat(chat_id)
        approval = self._effective_approval_policy_for_chat(chat_id)
        network = "enabled" if self._effective_network_access_for_chat(chat_id) else "disabled"

        lines = [
            "Update model permissions",
            f"Current: {label} ({source})",
            f"Sandbox: {sandbox} | Approval: {approval} | Network: {network}",
            "",
            "Choose a permission profile:",
        ]

        keyboard: list[list[InlineKeyboardButton]] = []
        ordered = ("read_only", "default", "full_access")
        for idx, profile_key in enumerate(ordered, start=1):
            item = PERMISSION_PROFILES[profile_key]
            item_label = str(item.get("label") or profile_key)
            description = str(item.get("description") or "")
            is_current = profile_key == key
            selected = " [current]" if is_current else ""
            lines.append(f"{idx}. {item_label}{selected}")
            lines.append(description)
            button_label = item_label
            if is_current:
                button_label = f"✓ {item_label}"
            keyboard.append([InlineKeyboardButton(button_label, callback_data=f"u:approval:set:{profile_key}")])
            lines.append("")

        if key != DEFAULT_PERMISSION_PROFILE:
            keyboard.append([InlineKeyboardButton("Use default", callback_data="u:approval:set_default")])

        keyboard.append(
            [
                InlineKeyboardButton("Refresh", callback_data="u:approval:refresh"),
                InlineKeyboardButton("Close", callback_data="u:approval:close"),
            ]
        )

        text = "\n".join(lines).strip()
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
