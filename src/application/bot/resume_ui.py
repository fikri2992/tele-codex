from __future__ import annotations

import asyncio
from typing import Any

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from src.domain.models import ResumePickerState
from src.shared.utils import _as_int, _format_relative_time, _truncate


class TeleBotResumeUIMixin:
    async def _fetch_resume_threads(self, mode: str, query: str) -> list[dict[str, Any]]:
        if mode == "all":
            active_task = asyncio.create_task(self.list_repo_threads(archived=False, query=query))
            archived_task = asyncio.create_task(self.list_repo_threads(archived=True, query=query))
            active_res, archived_res = await asyncio.gather(active_task, archived_task, return_exceptions=True)
            merged: dict[str, dict[str, Any]] = {}
            errors: list[Exception] = []
            for res in (active_res, archived_res):
                if isinstance(res, Exception):
                    errors.append(res)
                    continue
                if isinstance(res, list):
                    for t in res:
                        tid = t.get("id")
                        if isinstance(tid, str):
                            merged[tid] = t
            threads = list(merged.values())
            threads.sort(key=lambda t: _as_int(t.get("updatedAt")), reverse=True)
            if not threads and errors:
                raise errors[0]
            return threads
        if mode == "archived":
            return await self.list_repo_threads(archived=True, query=query)
        return await self.list_repo_threads(archived=False, query=query)

    def _thread_git_short(self, thread: dict[str, Any]) -> str:
        git_info = thread.get("gitInfo")
        if not isinstance(git_info, dict):
            return ""
        branch = git_info.get("branch")
        sha = git_info.get("sha")
        if isinstance(branch, str) and isinstance(sha, str) and sha:
            return f"{branch}@{sha[:7]}"
        if isinstance(branch, str) and branch:
            return branch
        if isinstance(sha, str) and sha:
            return sha[:7]
        return ""

    async def _render_resume_picker(
        self,
        chat_id: int,
        bot: Bot,
        *,
        reply_to: Any | None = None,
        edit_message_id: int | None = None,
    ) -> None:
        picker = self._resume_picker.get(chat_id)
        if picker is None:
            picker = ResumePickerState(mode="active")
            self._resume_picker[chat_id] = picker

        load_error: str | None = None
        try:
            threads = await asyncio.wait_for(self._fetch_resume_threads(picker.mode, picker.query), timeout=30.0)
        except asyncio.TimeoutError:
            threads = []
            load_error = "Timed out while loading sessions. Press Refresh to retry."
            if self._settings.codex_log_stderr:
                print(
                    f"[tele-codex] resume picker timeout mode={picker.mode} "
                    f"query={picker.query!r}"
                )
        except Exception as e:
            threads = []
            load_error = f"Failed to load sessions: {_truncate(str(e), 120)}"
            if self._settings.codex_log_stderr:
                print(f"[tele-codex] resume picker failed: {e}")
        page_size = 8
        total_pages = max(1, (len(threads) + page_size - 1) // page_size)
        picker.page = max(0, min(picker.page, total_pages - 1))

        start = picker.page * page_size
        end = start + page_size
        page_threads = threads[start:end]

        header = f"Resume session ({self._repo.name})"
        mode_txt = picker.mode.title()
        query_txt = picker.query if picker.query else "(none)"
        lines: list[str] = [
            header,
            f"Mode: {mode_txt} | Query: {query_txt} | Page: {picker.page + 1}/{total_pages}",
            "",
        ]

        if load_error:
            lines.append(load_error)
            lines.append("")

        if not page_threads:
            lines.append("No sessions found for this repo.")
        else:
            for idx, t in enumerate(page_threads, start=start + 1):
                title = self._thread_display_title(t)
                tid = t.get("id")
                subtitle = self.get_thread_subtitle(tid) if isinstance(tid, str) else None
                updated_at = t.get("updatedAt")
                updated_ts = _as_int(updated_at)
                rel = _format_relative_time(updated_ts) if updated_ts else ""
                git_short = self._thread_git_short(t)
                bits = [f"{idx}. {title}"]
                if subtitle:
                    bits.append(_truncate(subtitle, 36))
                if rel:
                    bits.append(rel)
                if git_short:
                    bits.append(git_short)
                lines.append(" | ".join(bits))

        keyboard: list[list[InlineKeyboardButton]] = []
        for t in page_threads:
            tid = t.get("id")
            if not isinstance(tid, str):
                continue
            title = _truncate(self._thread_display_title(t), 48)
            subtitle = self.get_thread_subtitle(tid)
            updated_at = t.get("updatedAt")
            updated_ts = _as_int(updated_at)
            rel = _format_relative_time(updated_ts) if updated_ts else ""
            label = title
            if subtitle:
                label = _truncate(f"{label} - {subtitle}", 60)
            if rel:
                label = _truncate(f"{label} ({rel})", 60)
            keyboard.append([InlineKeyboardButton(label, callback_data=f"u:resume:select:{tid}")])

        nav: list[InlineKeyboardButton] = []
        if picker.page > 0:
            nav.append(InlineKeyboardButton("Prev", callback_data="u:resume:prev"))
        if picker.page < total_pages - 1:
            nav.append(InlineKeyboardButton("Next", callback_data="u:resume:next"))
        if nav:
            keyboard.append(nav)

        keyboard.append(
            [
                InlineKeyboardButton(f"Mode: {mode_txt}", callback_data="u:resume:mode"),
                InlineKeyboardButton("Search", callback_data="u:resume:search"),
                InlineKeyboardButton("Refresh", callback_data="u:resume:refresh"),
            ]
        )
        extra_row: list[InlineKeyboardButton] = []
        if picker.query:
            extra_row.append(InlineKeyboardButton("Clear search", callback_data="u:resume:clear"))
        extra_row.append(InlineKeyboardButton("Close", callback_data="u:resume:close"))
        keyboard.append(extra_row)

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
                picker.message_id = edit_message_id
                return
            except BadRequest as e:
                if "message is not modified" not in str(e).lower():
                    pass

        if picker.message_id is not None:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=picker.message_id,
                    text=text,
                    reply_markup=markup,
                )
                return
            except BadRequest:
                picker.message_id = None

        if reply_to is not None:
            msg = await reply_to.reply_text(text, reply_markup=markup)
        else:
            msg = await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
        picker.message_id = msg.message_id

