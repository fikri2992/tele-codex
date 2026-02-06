from __future__ import annotations

import asyncio
from typing import Any

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from src.shared.utils import _format_relative_time, _format_unix_ts, _mask_email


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
        session_txt = title or "(none)"

        model, sandbox, approval, model_source, effort, effort_source = self._turn_config_summary(chat_id)
        default_model, default_sandbox, default_approval = self._app_default_summary()
        running = chat_id in self._active_turns
        run_txt = "running" if running else "idle"

        model_line = f"Model: {model} ({model_source})"

        lines = [
            "Tele-Codex",
            f"Repo: {self._repo.name}",
            f"Session: {session_txt}",
            f"Turn: {run_txt}",
            model_line,
            (f"Thinking: {effort} ({effort_source})" if effort else f"Thinking: default ({effort_source})"),
            f"Sandbox: {sandbox}",
            f"Approvals: {approval}",
        ]
        if default_model or default_sandbox or default_approval:
            fallback_model = default_model or "(default)"
            fallback_sandbox = default_sandbox or "(default)"
            fallback_approval = default_approval or "(default)"
            if (fallback_model, fallback_sandbox, fallback_approval) != (model, sandbox, approval):
                lines.append(f"Defaults: {fallback_model} | {fallback_sandbox} | {fallback_approval}")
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
                InlineKeyboardButton("Model", callback_data="u:panel:model"),
            ],
            [
                InlineKeyboardButton("Rename", callback_data="u:panel:rename"),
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
            except BadRequest:
                pass

        if reply_to is not None:
            msg = await reply_to.reply_text(text, reply_markup=markup)
        else:
            msg = await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
        self.set_panel_message_id(chat_id, msg.message_id)

    async def _build_status_text(self, chat_id: int) -> str:
        thread_id = self.get_thread_for_chat(chat_id)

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

        lines: list[str] = ["Tele-Codex status"]

        pid = self._codex.process_pid()
        running = self._codex.process_is_running()
        codex_line = f"Codex: {'running' if running else 'not running'}"
        if pid is not None:
            codex_line += f" (pid {pid})"
        lines.append(codex_line)

        turn_model, turn_sandbox, turn_approval, model_source, turn_effort, effort_source = self._turn_config_summary(chat_id)
        default_model, default_sandbox, default_approval = self._app_default_summary()

        lines.append(f"Repo: {self._repo.name}")
        lines.append(f"Turn config: model={turn_model}, sandbox={turn_sandbox}, approvals={turn_approval}")
        lines.append(f"Turn model source: {model_source}")
        lines.append(
            f"Turn thinking: {(turn_effort if turn_effort else 'default')} ({effort_source})"
        )
        lines.append(f"CWD: {self._settings.codex_cwd}")

        if self._settings.codex_sandbox_type == "workspaceWrite":
            roots = self._settings.codex_writable_roots
            roots_summary = roots[0] if roots else "(none)"
            if len(roots) > 1:
                roots_summary += f" (+{len(roots) - 1})"
            lines.append(f"Workspace write: net={self._settings.codex_network_access}, roots={roots_summary}")
        elif self._settings.codex_sandbox_type == "externalSandbox":
            net = "enabled" if self._settings.codex_network_access else "restricted"
            lines.append(f"External sandbox net: {net}")

        if default_model or default_sandbox or default_approval:
            d_model = default_model or "(default)"
            d_sandbox = default_sandbox or "(default)"
            d_approval = default_approval or "(default)"
            lines.append(f"App defaults: model={d_model}, sandbox={d_sandbox}, approvals={d_approval}")
        elif isinstance(config_res, Exception):
            lines.append(f"App defaults: unavailable ({type(config_res).__name__})")

        lines.append(f"Chat thread: {thread_id or '(none)'}")
        lines.append(
            f"Active turns: {self._codex.active_turns_count()} | Pending approvals: {len(self._pending_approvals)}"
        )

        # Auth / rate limits
        if isinstance(account_res, Exception):
            lines.append(f"Auth: error ({type(account_res).__name__}: {account_res})")
        else:
            requires = account_res.get("requiresOpenaiAuth")
            account = account_res.get("account")
            if account is None:
                lines.append(f"Auth: none (requiresOpenaiAuth={requires})")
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
                lines.append(
                    "Auth: "
                    + acc_type
                    + (f" ({', '.join(details)})" if details else "")
                    + (f" | requiresOpenaiAuth={requires}" if requires is not None else "")
                )
            else:
                lines.append(f"Auth: {account} (requiresOpenaiAuth={requires})")

        if isinstance(rate_res, Exception):
            lines.append(f"Rate limits: error ({type(rate_res).__name__}: {rate_res})")
        else:
            snapshot = rate_res.get("rateLimits") if isinstance(rate_res, dict) else None
            if not isinstance(snapshot, dict):
                lines.append("Rate limits: unavailable")
            else:
                plan = snapshot.get("planType")
                credits = snapshot.get("credits")
                if isinstance(plan, str) and plan:
                    lines.append(f"Plan: {plan}")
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
                        lines.append("Credits: " + ", ".join(credit_bits))

                for label in ("primary", "secondary"):
                    window = snapshot.get(label)
                    if not isinstance(window, dict):
                        continue
                    used = window.get("usedPercent")
                    resets_at = window.get("resetsAt")
                    duration = window.get("windowDurationMins")
                    parts: list[str] = []
                    if used is not None:
                        parts.append(f"{used}% used")
                    if duration is not None:
                        parts.append(f"window={duration}m")
                    if resets_at is not None:
                        rel = _format_relative_time(resets_at if isinstance(resets_at, int) else None)
                        reset_txt = _format_unix_ts(resets_at if isinstance(resets_at, int) else None)
                        parts.append(f"resets={reset_txt}" + (f" ({rel})" if rel else ""))
                    if parts:
                        lines.append(f"{label.title()}: " + ", ".join(parts))

        return "\n".join(lines)

