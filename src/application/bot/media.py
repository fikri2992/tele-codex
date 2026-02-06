from __future__ import annotations

import mimetypes
import time
from pathlib import Path

from telegram import Update
from telegram.ext import ContextTypes


class TeleBotMediaMixin:
    def _media_upload_dir(self) -> Path:
        return Path(self._settings.codex_cwd) / "data" / "uploads"

    def _guess_image_suffix(self, *, filename: str | None, mime_type: str | None) -> str:
        if filename:
            suffix = Path(filename).suffix.strip()
            if suffix:
                return suffix
        if mime_type:
            guessed = mimetypes.guess_extension(mime_type, strict=False)
            if guessed:
                return guessed
        return ".jpg"

    def _cleanup_old_uploads(self, upload_dir: Path, *, max_age_s: int = 24 * 60 * 60) -> None:
        now = time.time()
        try:
            files = list(upload_dir.glob("*"))
        except Exception:
            return
        for path in files:
            try:
                if not path.is_file():
                    continue
                age = now - path.stat().st_mtime
                if age > max_age_s:
                    path.unlink(missing_ok=True)
            except Exception:
                continue

    async def handle_media(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        message = update.effective_message
        if message is None or update.effective_chat is None:
            return
        chat_id = update.effective_chat.id

        file_id: str | None = None
        suffix = ".jpg"
        if message.photo:
            file_id = message.photo[-1].file_id
            suffix = ".jpg"
        elif (
            message.document is not None
            and isinstance(message.document.mime_type, str)
            and message.document.mime_type.startswith("image/")
        ):
            file_id = message.document.file_id
            suffix = self._guess_image_suffix(
                filename=message.document.file_name,
                mime_type=message.document.mime_type,
            )

        if not file_id:
            return

        upload_dir = self._media_upload_dir()
        upload_dir.mkdir(parents=True, exist_ok=True)
        stamp = int(time.time() * 1000)
        local_path = upload_dir / f"img_{chat_id}_{message.message_id}_{stamp}{suffix}"

        try:
            tg_file = await context.bot.get_file(file_id)
            await tg_file.download_to_drive(custom_path=str(local_path))
        except Exception as e:
            await message.reply_text(f"Failed to download image: {e}")
            return

        caption = (message.caption or "").strip()
        input_items: list[dict[str, str]] = []
        if caption:
            input_items.append({"type": "text", "text": caption})
        input_items.append({"type": "localImage", "path": str(local_path)})

        queue_pos = self._enqueue_turn(
            chat_id,
            text=caption or None,
            input_items=input_items,
            reply_to_message_id=message.message_id,
        )

        worker = self._queue_workers.get(chat_id)
        worker_running = worker is not None and not worker.done()
        if worker_running:
            try:
                await message.reply_text(
                    f"Image queued (#{queue_pos}).",
                    disable_notification=True,
                )
            except Exception:
                pass
        else:
            self._queue_workers[chat_id] = self._create_queue_worker(chat_id, context.bot)

        self._cleanup_old_uploads(upload_dir)
        try:
            await self._render_panel(chat_id, context.bot)
        except Exception:
            pass
