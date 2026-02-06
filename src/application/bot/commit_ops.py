from __future__ import annotations

import asyncio
import re
import subprocess
from typing import Any

from src.shared.utils import _as_clean_str

COMMIT_FAST_MODEL = "gpt-5.1-codex-mini"
COMMIT_FAST_EFFORT = "medium"


class TeleBotCommitOpsMixin:
    async def _resolve_commit_overrides(self, chat_id: int) -> tuple[str | None, str | None]:
        preferred_model = COMMIT_FAST_MODEL
        preferred_effort = COMMIT_FAST_EFFORT

        selected_model = self.get_selected_model_for_chat(chat_id)
        chosen_model: str | None = preferred_model
        chosen_effort: str | None = preferred_effort
        try:
            models = await self._refresh_models(force=False, max_age_s=300.0)
            known_ids = {_as_clean_str(item.get("id")) for item in models if isinstance(item, dict)}
            known_ids.discard(None)
            if known_ids and preferred_model not in known_ids:
                chosen_model = selected_model
        except Exception:
            chosen_model = selected_model

        target_model = chosen_model or self._effective_model_id_for_chat(chat_id)
        supported = self._supported_efforts_for_model(target_model)
        if supported and preferred_effort not in supported:
            fallback_effort, _source = self._effective_effort_summary(chat_id, target_model)
            chosen_effort = fallback_effort
        return (chosen_model, chosen_effort)

    async def _git_run(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        def _run() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", *args],
                cwd=str(self._repo.root),
                capture_output=True,
                text=True,
                check=False,
            )

        return await asyncio.to_thread(_run)

    def _clip_text(self, text: str, *, max_lines: int, max_chars: int) -> str:
        raw_lines = text.splitlines()
        clipped_lines = raw_lines[:max_lines]
        out = "\n".join(clipped_lines)
        if len(out) > max_chars:
            out = out[:max_chars].rstrip() + "\n... (truncated)"
        elif len(raw_lines) > max_lines:
            out = out.rstrip() + "\n... (truncated)"
        return out

    async def _build_commit_input_context(self) -> dict[str, Any]:
        status_proc = await self._git_run(["status", "--porcelain=v1"])
        status_text = status_proc.stdout or ""
        has_changes = bool(status_text.strip())
        if not has_changes:
            return {"has_changes": False, "status": "", "diff": ""}

        staged_proc = await self._git_run(["diff", "--cached", "--no-color"])
        unstaged_proc = await self._git_run(["diff", "--no-color"])
        untracked_proc = await self._git_run(["ls-files", "--others", "--exclude-standard"])

        sections: list[str] = []
        staged = (staged_proc.stdout or "").strip()
        if staged:
            sections.append("## Staged diff\n" + staged)
        unstaged = (unstaged_proc.stdout or "").strip()
        if unstaged:
            sections.append("## Unstaged diff\n" + unstaged)
        untracked = (untracked_proc.stdout or "").strip()
        if untracked:
            sections.append("## Untracked files\n" + untracked)

        combined_diff = "\n\n".join(sections).strip()
        return {
            "has_changes": True,
            "status": self._clip_text(status_text.strip(), max_lines=200, max_chars=6000),
            "diff": self._clip_text(combined_diff, max_lines=350, max_chars=16000),
        }

    def _build_commit_prompt(self, instruction: str | None, *, status_snapshot: str, diff_snapshot: str) -> str:
        clean = " ".join((instruction or "").split()).strip()
        lines = [
            "Generate a single high-quality git commit message for the provided changes.",
            "You are ONLY drafting the commit message, not performing git actions.",
            "",
            "Commit message rules (must follow):",
            "1) Subject in imperative mood, no trailing period, max 72 chars.",
            "2) Subject must be specific to the real code change.",
            "3) Prefer Conventional Commit style when appropriate: type(scope): summary.",
            "4) Add body only when useful; explain why and impact, wrapped around 72 chars.",
            "5) Add footer only when required (example: BREAKING CHANGE: ...).",
            "",
            "Output format (strict):",
            "First line: subject",
            "Second line: blank",
            "Remaining lines: optional body/footer",
            "Do not include markdown fences or explanations.",
        ]
        if clean:
            lines.extend(["", f"Additional user instruction: {clean}"])
        lines.extend(
            [
                "",
                "Repository status snapshot:",
                status_snapshot or "(none)",
                "",
                "Changes snapshot:",
                diff_snapshot or "(none)",
            ]
        )
        return "\n".join(lines)

    def _strip_code_fences(self, text: str) -> str:
        raw = text.strip()
        if raw.startswith("```"):
            lines = raw.splitlines()
            if len(lines) >= 2:
                lines = lines[1:]
            if lines and lines[-1].strip().startswith("```"):
                lines = lines[:-1]
            return "\n".join(lines).strip()
        return raw

    def _extract_commit_message(self, draft: str) -> tuple[str, str, list[str]]:
        notes: list[str] = []
        text = self._strip_code_fences(draft)
        text = text.replace("\r\n", "\n").strip()
        if not text:
            return ("", "", ["Model returned an empty commit message draft."])

        lines = text.split("\n")
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and re.match(
            r"^(here(?:'s| is)|commit message|suggested commit message)\b",
            lines[0].strip(),
            re.IGNORECASE,
        ):
            lines.pop(0)
            while lines and not lines[0].strip():
                lines.pop(0)
        if not lines:
            return ("", "", ["Model returned an empty commit message draft."])

        subject = lines[0].strip()
        subject = re.sub(r"^subject\s*:\s*", "", subject, flags=re.IGNORECASE).strip()
        subject = subject.strip("`\"' ")
        subject = re.sub(r"\s+", " ", subject).strip()
        if subject.endswith("."):
            subject = subject[:-1].rstrip()
            notes.append("Removed trailing period from subject.")
        if len(subject) > 72:
            subject = subject[:72].rstrip()
            notes.append("Subject exceeded 72 chars and was truncated.")

        body_lines = lines[1:]
        while body_lines and not body_lines[0].strip():
            body_lines.pop(0)
        if body_lines and re.match(r"^body\s*:\s*$", body_lines[0].strip(), re.IGNORECASE):
            body_lines = body_lines[1:]
        body = "\n".join(body_lines).strip()
        return (subject, body, notes)

    async def _apply_local_commit(self, draft: str) -> str:
        subject, body, notes = self._extract_commit_message(draft)
        if not subject:
            subject = "chore: update project files"
            notes.append("Fallback subject was used because draft subject was invalid.")

        add_proc = await self._git_run(["add", "-A"])
        if add_proc.returncode != 0:
            err = (add_proc.stderr or add_proc.stdout or "git add failed").strip()
            return f"Commit failed while staging changes:\n{err}"

        staged_proc = await self._git_run(["diff", "--cached", "--name-only"])
        staged_names = [line.strip() for line in (staged_proc.stdout or "").splitlines() if line.strip()]
        if not staged_names:
            return "No changes to commit."

        args = ["commit", "-m", subject]
        if body:
            args.extend(["-m", body])
        commit_proc = await self._git_run(args)
        if commit_proc.returncode != 0:
            raw_err = (commit_proc.stderr or commit_proc.stdout or "git commit failed").strip()
            if "nothing to commit" in raw_err.lower():
                return "No changes to commit."
            return f"Commit failed:\n{raw_err}"

        sha_proc = await self._git_run(["rev-parse", "--short", "HEAD"])
        sha = (sha_proc.stdout or "").strip() or "(unknown)"
        lines = [
            f"Committed successfully: {sha}",
            f"Message: {subject}",
            f"Files: {len(staged_names)}",
        ]
        if notes:
            lines.append("Note: " + " ".join(notes))
        return "\n".join(lines)
