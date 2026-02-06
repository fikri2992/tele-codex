from __future__ import annotations

import asyncio
from typing import Any

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from src.shared.utils import _format_relative_time, _format_unix_ts, _mask_email, _truncate


class TeleBotPanelUIMixin:
    def _panel_text(self, chat_id: int) -> str:
        thread_id = self.get_thread_for_chat(chat_id)
        title = None
        if thread_id:
            title = self.get_thread_title(thread_id)
            if not title:
                cached = self._thread_cache.get(thread_id)
                if isinstance(cached, dict):
                    title = self._thread_display_title(cached)
        subtitle = self.get_thread_subtitle(thread_id) if thread_id else None
        session_txt = title or "(none)"

        model, sandbox, approval, model_source, effort, effort_source = self._turn_config_summary(chat_id)
        _perm_key, perm_label, perm_source = self._permission_profile_status(chat_id)
        default_model, _default_sandbox, _default_approval = self._app_default_summary()
        mode_txt = self._mode_badge(chat_id)

        model_line = f"Model: {model} ({model_source})"

        lines = [
            "Tele-Codex",
            f"Repo: {self._repo.name}",
            f"Session: {session_txt}",
            (f"Context: {subtitle}" if subtitle else "Context: (none)"),
            f"Mode: {mode_txt}",
            f"Queue: {self._queued_turn_count(chat_id)}",
            model_line,
            (f"Thinking: {effort} ({effort_source})" if effort else f"Thinking: default ({effort_source})"),
            f"Permissions: {perm_label} ({perm_source})",
            f"Sandbox: {sandbox}",
            f"Approvals: {approval}",
        ]
        if default_model and default_model != model:
            lines.append(f"Model default: {default_model}")
        return "\n".join(lines)

    def _panel_markup(self) -> InlineKeyboardMarkup:
        keyboard: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton("New", callback_data="u:panel:new"),
                InlineKeyboardButton("Resume", callback_data="u:panel:resume"),
                InlineKeyboardButton("Stop", callback_data="u:panel:stop"),
            ],
            [
                InlineKeyboardButton("Status", callback_data="u:panel:status"),
                InlineKeyboardButton("Approval", callback_data="u:panel:approval"),
                InlineKeyboardButton("Model", callback_data="u:panel:model"),
            ],
            [
                InlineKeyboardButton("Queue", callback_data="u:panel:queue"),
                InlineKeyboardButton("Rename", callback_data="u:panel:rename"),
            ],
            [
                InlineKeyboardButton("Pin", callback_data="u:panel:pin"),
                InlineKeyboardButton("Refresh", callback_data="u:panel:refresh"),
            ],
        ]
        return InlineKeyboardMarkup(keyboard)

    async def _render_panel(
        self,
        chat_id: int,
        bot: Bot,
        *,
        reply_to: Any | None = None,
        edit_message_id: int | None = None,
    ) -> None:
        try:
            await self._refresh_app_config(force=False, max_age_s=30.0)
        except Exception:
            pass
        text = self._panel_text(chat_id)
        markup = self._panel_markup()

        panel_id = edit_message_id or self.get_panel_message_id(chat_id)
        if panel_id is not None:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=panel_id,
                    text=text,
                    reply_markup=markup,
                )
                self.set_panel_message_id(chat_id, panel_id)
                return
            except BadRequest as e:
                msg = str(e).lower()
                if "message is not modified" in msg:
                    self.set_panel_message_id(chat_id, panel_id)
                    return
                # Fallback to a new panel message only when the previous one is no longer editable.
                if "message to edit not found" in msg or "message can't be edited" in msg:
                    pass
                else:
                    raise

        if reply_to is not None:
            msg = await reply_to.reply_text(text, reply_markup=markup)
        else:
            msg = await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
        self.set_panel_message_id(chat_id, msg.message_id)

    def _compact_thread_id(self, thread_id: str | None) -> str:
        if not thread_id:
            return "(none)"
        if len(thread_id) <= 24:
            return thread_id
        return f"{thread_id[:10]}...{thread_id[-8:]}"

    def _compact_path(self, path: str, *, max_len: int = 64) -> str:
        clean = path.strip()
        if len(clean) <= max_len:
            return clean
        tail_len = max(16, max_len - 3)
        return "..." + clean[-tail_len:]

    def _compact_rate_window(self, label: str, window: dict[str, Any] | None) -> str | None:
        if not isinstance(window, dict):
            return None
        used = window.get("usedPercent")
        resets_at = window.get("resetsAt")

        parts: list[str] = []
        if used is not None:
            parts.append(f"{used}%")
        if isinstance(resets_at, int):
            parts.append(f"reset {_format_unix_ts(resets_at)}")
        if not parts:
            return None
        return f"{label} {' '.join(parts)}"

    async def _build_status_text(self, chat_id: int, *, verbose: bool = False) -> str:
        thread_id = self.get_thread_for_chat(chat_id)
        title = None
        if thread_id:
            title = self.get_thread_title(thread_id)
            if not title:
                cached = self._thread_cache.get(thread_id)
                if isinstance(cached, dict):
                    title = self._thread_display_title(cached)

        session_txt = title or "(none)"
        thread_label = "Untitled session" if thread_id and session_txt == "(none)" else session_txt
        thread_label = _truncate(thread_label, 56)
        turn_txt = "running" if chat_id in self._active_turns else "idle"
        mode_txt = self._mode_badge(chat_id)

        config_task = asyncio.create_task(
            asyncio.wait_for(self._refresh_app_config(force=False, max_age_s=0.0), timeout=4.0)
        )
        account_task = asyncio.create_task(
            asyncio.wait_for(self._codex.account_read(refresh_token=False), timeout=8.0)
        )
        rate_task = asyncio.create_task(asyncio.wait_for(self._codex.rate_limits_read(), timeout=8.0))
        config_res, account_res, rate_res = await asyncio.gather(
            config_task, account_task, rate_task, return_exceptions=True
        )

        pid = self._codex.process_pid()
        running = self._codex.process_is_running()
        codex_line = f"Codex: {'running' if running else 'not running'}"
        if pid is not None:
            codex_line += f" (pid {pid})"

        turn_model, turn_sandbox, turn_approval, model_source, turn_effort, effort_source = self._turn_config_summary(chat_id)
        _perm_key, perm_label, perm_source = self._permission_profile_status(chat_id)
        default_model, default_sandbox, default_approval = self._app_default_summary()
        thinking_value = turn_effort if turn_effort else "default"

        auth_line = "Auth: unavailable"
        auth_verbose_line = auth_line
        if isinstance(account_res, Exception):
            auth_line = f"Auth: error ({type(account_res).__name__})"
            auth_verbose_line = f"Auth: error ({type(account_res).__name__}: {account_res})"
        else:
            requires = account_res.get("requiresOpenaiAuth")
            account = account_res.get("account")
            if account is None:
                auth_line = "Auth: none"
                if requires is not None:
                    auth_line += f" | requiresOpenaiAuth={requires}"
                auth_verbose_line = auth_line
            elif isinstance(account, dict):
                acc_type = str(account.get("type") or "unknown")
                details: list[str] = []
                if acc_type.lower() == "chatgpt":
                    email = account.get("email")
                    if isinstance(email, str) and email:
                        details.append(_mask_email(email))
                    plan = account.get("planType")
                    if isinstance(plan, str) and plan:
                        details.append(f"plan={plan}")
                auth_line = "Auth: " + acc_type + (f" ({', '.join(details)})" if details else "")
                auth_verbose_line = auth_line + (f" | requiresOpenaiAuth={requires}" if requires is not None else "")
            else:
                auth_line = f"Auth: {account}"
                auth_verbose_line = f"Auth: {account} (requiresOpenaiAuth={requires})"

        plan_line: str | None = None
        credits_line: str | None = None
        limits_compact_lines: list[str] = ["unavailable"]
        limits_verbose_lines: list[str] = ["Rate limits: unavailable"]

        if isinstance(rate_res, Exception):
            limits_compact_lines = [f"error ({type(rate_res).__name__})"]
            limits_verbose_lines = [f"Rate limits: error ({type(rate_res).__name__}: {rate_res})"]
        else:
            snapshot = rate_res.get("rateLimits") if isinstance(rate_res, dict) else None
            if isinstance(snapshot, dict):
                limits_verbose_lines = []

                plan = snapshot.get("planType")
                credits = snapshot.get("credits")
                if isinstance(plan, str) and plan:
                    plan_line = f"Plan: {plan}"
                    limits_verbose_lines.append(plan_line)
                if isinstance(credits, dict):
                    bal = credits.get("balance")
                    has_credits = credits.get("hasCredits")
                    unlimited = credits.get("unlimited")
                    credit_bits: list[str] = []
                    if isinstance(has_credits, bool):
                        credit_bits.append(f"hasCredits={has_credits}")
                    if isinstance(unlimited, bool) and unlimited:
                        credit_bits.append("unlimited")
                    if isinstance(bal, str) and bal:
                        credit_bits.append(f"balance={bal}")
                    if credit_bits:
                        credits_line = "Credits: " + ", ".join(credit_bits)
                        limits_verbose_lines.append(credits_line)

                compact_windows: list[str] = []
                for label in ("primary", "secondary"):
                    window = snapshot.get(label)
                    if not isinstance(window, dict):
                        continue

                    compact_window = self._compact_rate_window(label.title(), window)
                    if compact_window:
                        compact_windows.append(compact_window)

                    used = window.get("usedPercent")
                    resets_at = window.get("resetsAt")
                    duration = window.get("windowDurationMins")
                    parts: list[str] = []
                    if used is not None:
                        parts.append(f"{used}% used")
                    if duration is not None:
                        parts.append(f"window={duration}m")
                    if isinstance(resets_at, int):
                        rel = _format_relative_time(resets_at)
                        reset_txt = _format_unix_ts(resets_at)
                        parts.append(f"resets={reset_txt}" + (f" ({rel})" if rel else ""))
                    if parts:
                        limits_verbose_lines.append(f"{label.title()}: " + ", ".join(parts))

                if compact_windows:
                    limits_compact_lines = compact_windows
                elif not limits_verbose_lines:
                    limits_compact_lines = ["unavailable"]
                    limits_verbose_lines = ["Rate limits: unavailable"]

        if not verbose:
            lines: list[str] = [
                "Tele-Codex status",
                "",
                "Session",
                f"Name: {thread_label}",
                f"ID: {self._compact_thread_id(thread_id)}",
                f"State: {turn_txt} | mode={mode_txt} | turns={self._codex.active_turns_count()} | approvals={len(self._pending_approvals)}",
                codex_line,
                f"Queue: {self._queued_turn_count(chat_id)}",
                "",
                "Config",
                f"Model: {turn_model}",
                f"Thinking: {thinking_value}",
                f"Permissions: {perm_label} ({perm_source})",
                f"Sandbox: {turn_sandbox}",
                f"Approvals: {turn_approval}",
                "",
                "Account",
                auth_line,
            ]
            if plan_line and "plan=" not in auth_line:
                lines.append(plan_line)
            lines.append("")
            lines.append("Limits")
            lines.extend(limits_compact_lines)
            lines.append("Tip: /status full for detailed diagnostics.")
            return "\n".join(lines)

        lines = [
            "Tele-Codex status (full)",
            "",
            "Session",
            f"Repo: {self._repo.name}",
            f"Session: {session_txt}",
            f"Turn: {turn_txt}",
            f"Mode: {mode_txt}",
            f"Thread ID: {thread_id or '(none)'}",
            f"Thread label: {_truncate(thread_label, 160)}",
            "",
            "Turn config",
            f"Model: {turn_model} ({model_source})",
            f"Thinking: {thinking_value} ({effort_source})",
            f"Permissions: {perm_label} ({perm_source})",
            f"Sandbox: {turn_sandbox}",
            f"Approvals: {turn_approval}",
        ]

        if default_model or default_sandbox or default_approval:
            d_model = default_model or "(default)"
            d_sandbox = default_sandbox or "(default)"
            d_approval = default_approval or "(default)"
            lines.append(f"App defaults: model={d_model}, sandbox={d_sandbox}, approvals={d_approval}")
        elif isinstance(config_res, Exception):
            lines.append(f"App defaults: unavailable ({type(config_res).__name__})")

        lines.extend(
            [
                "",
                "Runtime",
                codex_line,
                f"CWD: {self._settings.codex_cwd}",
                f"CWD (compact): {self._compact_path(self._settings.codex_cwd)}",
            ]
        )

        if self._settings.codex_sandbox_type == "workspaceWrite":
            roots = self._settings.codex_writable_roots
            roots_summary = roots[0] if roots else "(none)"
            if len(roots) > 1:
                roots_summary += f" (+{len(roots) - 1})"
            lines.append(f"Workspace write: net={self._settings.codex_network_access}, roots={roots_summary}")
        elif self._settings.codex_sandbox_type == "externalSandbox":
            net = "enabled" if self._settings.codex_network_access else "restricted"
            lines.append(f"External sandbox net: {net}")

        lines.extend(
            [
                f"Active turns: {self._codex.active_turns_count()}",
                f"Pending approvals: {len(self._pending_approvals)}",
                "",
                "Account",
                auth_verbose_line,
                "",
                "Rate limits",
            ]
        )
        lines.extend(limits_verbose_lines)

        return "\n".join(lines)
