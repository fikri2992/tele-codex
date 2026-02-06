from __future__ import annotations

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes


class TeleBotApprovalsMixin:
    async def handle_approval_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        if not self._is_allowed(update):
            await query.answer("Unauthorized.", show_alert=True)
            return
        data = query.data or ""
        # Format: a:<approval_key>:<decision>
        if not data.startswith("a:"):
            return
        parts = data.split(":", 2)
        if len(parts) != 3:
            return
        _, approval_key, decision = parts
        pending = self._pending_approvals.get(approval_key)
        if pending is None:
            await query.answer("Expired.", show_alert=True)
            return
        if pending.decision_fut.done():
            await query.answer("Already handled.")
            return
        pending.decision_fut.set_result(decision)
        await query.answer(f"Sent: {decision}")
        try:
            await query.edit_message_text(f"Approval decision: {decision}")
        except BadRequest:
            pass

    async def maybe_send_pending_approval_prompts(self, bot: Bot) -> None:
        for key, pending in list(self._pending_approvals.items()):
            if pending.prompt_message_id is not None:
                continue

            method = pending.method or "item/commandExecution/requestApproval"
            params = pending.params

            buttons: list[list[InlineKeyboardButton]] = [
                [
                    InlineKeyboardButton("Approve", callback_data=f"a:{key}:accept"),
                    InlineKeyboardButton("Decline", callback_data=f"a:{key}:decline"),
                ]
            ]
            buttons.append(
                [InlineKeyboardButton("Approve (session)", callback_data=f"a:{key}:acceptForSession")]
            )
            buttons.append([InlineKeyboardButton("Cancel turn", callback_data=f"a:{key}:cancel")])

            text_lines = ["Approval requested."]
            if method == "item/commandExecution/requestApproval":
                cmd = (params or {}).get("command")
                cwd = (params or {}).get("cwd")
                reason = (params or {}).get("reason")
                if cmd:
                    text_lines.append(f"\nCommand:\n{cmd}")
                if cwd:
                    text_lines.append(f"\nCWD:\n{cwd}")
                if reason:
                    text_lines.append(f"\nReason:\n{reason}")
            elif method == "item/fileChange/requestApproval":
                item_id = (params or {}).get("itemId")
                reason = (params or {}).get("reason")
                if item_id and isinstance(item_id, str):
                    item = self._codex.lookup_file_change_item(item_id) or {}
                    changes = item.get("changes") or []
                    paths = []
                    for c in changes:
                        p = c.get("path")
                        if isinstance(p, str):
                            paths.append(p)
                    if paths:
                        text_lines.append("\nFiles:\n" + "\n".join(f"- {p}" for p in paths[:20]))
                        if len(paths) > 20:
                            text_lines.append(f"... and {len(paths) - 20} more")
                if reason:
                    text_lines.append(f"\nReason:\n{reason}")

            prompt = await bot.send_message(
                chat_id=pending.chat_id,
                text="\n".join(text_lines),
                reply_markup=InlineKeyboardMarkup(buttons),
            )
            pending.prompt_message_id = prompt.message_id


