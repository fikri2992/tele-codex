from __future__ import annotations

import asyncio

from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)
from telegram import BotCommand

from src.adapters.config.env import _load_settings
from src.adapters.telegram.bot import TeleCodexBot


def _bot_command_catalog() -> list[BotCommand]:
    return [
        BotCommand("help", "Show help"),
        BotCommand("new", "Start a fresh session"),
        BotCommand("resume", "Resume a session"),
        BotCommand("rename", "Rename current session"),
        BotCommand("approval", "Set permission profile"),
        BotCommand("model", "Select model and thinking"),
        BotCommand("queue", "Show queued turns"),
        BotCommand("review", "Run code review"),
        BotCommand("commit", "Commit current changes"),
        BotCommand("panel", "Show session panel"),
        BotCommand("thread", "Show current thread id"),
        BotCommand("status", "Show bot and Codex status"),
        BotCommand("stop", "Interrupt active turn"),
        BotCommand("cancel", "Cancel active prompt"),
    ]


async def main() -> None:
    settings = _load_settings()
    tele_bot = TeleCodexBot(settings)
    await tele_bot.start()

    # Allow control commands (e.g. /stop) to be processed while a long-running turn is streaming.
    app = Application.builder().token(settings.telegram_bot_token).concurrent_updates(8).build()

    app.add_handler(CommandHandler(["start", "help"], tele_bot.handle_help))
    app.add_handler(CommandHandler("new", tele_bot.handle_new))
    app.add_handler(CommandHandler("resume", tele_bot.handle_resume))
    app.add_handler(CommandHandler("rename", tele_bot.handle_rename))
    app.add_handler(CommandHandler("approval", tele_bot.handle_approval))
    app.add_handler(CommandHandler("model", tele_bot.handle_model))
    app.add_handler(CommandHandler("queue", tele_bot.handle_queue))
    app.add_handler(CommandHandler("review", tele_bot.handle_review))
    app.add_handler(CommandHandler("commit", tele_bot.handle_commit))
    app.add_handler(CommandHandler("panel", tele_bot.handle_panel))
    app.add_handler(CommandHandler("cancel", tele_bot.handle_cancel))
    app.add_handler(CommandHandler("thread", tele_bot.handle_thread))
    app.add_handler(CommandHandler("status", tele_bot.handle_status))
    app.add_handler(CommandHandler("stop", tele_bot.handle_stop))
    app.add_handler(CallbackQueryHandler(tele_bot.handle_approval_callback, pattern=r"^a:"))
    app.add_handler(CallbackQueryHandler(tele_bot.handle_ui_callback, pattern=r"^u:"))
    app.add_handler(MessageHandler(filters.PHOTO, tele_bot.handle_media))
    app.add_handler(MessageHandler(filters.Document.IMAGE, tele_bot.handle_media))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, tele_bot.handle_text))

    approval_task: asyncio.Task[None] | None = None
    app_initialized = False
    app_started = False
    polling_started = False

    try:
        await app.initialize()
        app_initialized = True
        await app.bot.set_my_commands(_bot_command_catalog())
        await app.start()
        app_started = True

        async def approval_loop() -> None:
            while True:
                await tele_bot.maybe_send_pending_approval_prompts(app.bot)
                await asyncio.sleep(1.0)

        approval_task = asyncio.create_task(approval_loop(), name="approval-loop")

        await app.updater.start_polling()
        polling_started = True
        print("Tele-Codex is running. Press Ctrl+C to stop.")

        try:
            await asyncio.Event().wait()
        except (asyncio.CancelledError, KeyboardInterrupt):
            pass
    finally:
        if approval_task is not None:
            approval_task.cancel()
            await asyncio.gather(approval_task, return_exceptions=True)

        if polling_started:
            stop_updater = getattr(app.updater, "stop", None)
            if callable(stop_updater):
                res = stop_updater()
                if asyncio.iscoroutine(res):
                    await res

        if app_started:
            await app.stop()
        if app_initialized:
            await app.shutdown()

        await tele_bot.close()


def run() -> None:
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
