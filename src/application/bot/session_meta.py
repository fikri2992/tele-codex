from __future__ import annotations

from src.adapters.storage.state_store import _save_state
from src.domain.models import QueuedTurn
from src.shared.utils import _truncate


class TeleBotSessionMetaMixin:
    def get_thread_subtitle(self, thread_id: str) -> str | None:
        subtitles = self._state.get("thread_subtitles") or {}
        value = subtitles.get(thread_id)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    def set_thread_subtitle(self, thread_id: str, subtitle: str) -> None:
        clean = subtitle.strip()
        if not clean:
            return
        self._state.setdefault("thread_subtitles", {})[thread_id] = clean
        _save_state(self._state)

    def _subtitle_from_queued_turn(self, queued: QueuedTurn) -> str | None:
        if queued.kind == "review":
            target = queued.review_target if isinstance(queued.review_target, dict) else {}
            target_type = str(target.get("type") or "").strip()
            if target_type == "baseBranch":
                branch = str(target.get("branch") or "").strip()
                if branch:
                    return _truncate(f"Review: branch {branch}", 80)
                return "Review: branch"
            if target_type == "commit":
                sha = str(target.get("sha") or "").strip()
                if sha:
                    return _truncate(f"Review: commit {sha}", 80)
                return "Review: commit"
            if target_type == "custom":
                return "Review: custom request"
            return "Review: uncommitted changes"
        if queued.kind == "commit":
            text = " ".join((queued.text or "").split()).strip()
            if text:
                return _truncate(f"Commit: {text}", 80)
            return "Commit: current changes"

        inputs = queued.input_items if isinstance(queued.input_items, list) else []
        has_image = any(
            isinstance(entry, dict) and str(entry.get("type") or "").strip() in {"localImage", "image"}
            for entry in inputs
        )
        text = (queued.text or "").strip()
        if has_image:
            if text:
                return _truncate(text, 80)
            return "Image prompt"
        if text:
            return _truncate(text, 80)
        return None

    def _ensure_thread_subtitle(self, thread_id: str, queued: QueuedTurn) -> None:
        if self.get_thread_subtitle(thread_id):
            return
        subtitle = self._subtitle_from_queued_turn(queued)
        if subtitle:
            self.set_thread_subtitle(thread_id, subtitle)
