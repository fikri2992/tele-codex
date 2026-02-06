from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from telegram import Update

from src.adapters.codex.app_server import CodexAppServer
from src.adapters.config.env import Settings
from src.adapters.repo.git_repo import _detect_repo_info
from src.adapters.storage.state_store import _load_state, _save_state
from src.domain.constants import DEFAULT_PERMISSION_PROFILE, DEFAULT_THREAD_SOURCE_KINDS, PERMISSION_PROFILES
from src.domain.models import ChatInputState, PendingApproval, ResumePickerState
from src.shared.utils import _as_clean_str, _as_int, _is_path_under, _normalize_git_origin
class TeleBotCoreMixin:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._state = _load_state()
        self._codex = CodexAppServer(settings)
        self._repo = _detect_repo_info(settings.codex_cwd)
        self._pending_approvals: dict[str, PendingApproval] = {}
        self._chat_locks: dict[int, asyncio.Lock] = {}
        self._active_turns: dict[int, tuple[str, str]] = {}
        self._thread_cache: dict[str, dict[str, Any]] = {}
        self._resume_picker: dict[int, ResumePickerState] = {}
        self._chat_input: dict[int, ChatInputState] = {}
        self._app_config_cache: dict[str, Any] | None = None
        self._app_config_fetched_at = 0.0
        self._app_config_lock = asyncio.Lock()
        self._models_cache: list[dict[str, Any]] = []
        self._models_fetched_at = 0.0
        self._models_lock = asyncio.Lock()
        self._codex.set_approval_prompter(self._prompt_approval)

    async def start(self) -> None:
        await self._codex.start()
        try:
            await self._refresh_app_config(force=True)
        except Exception:
            pass

    async def close(self) -> None:
        await self._codex.close()

    def _get_lock(self, chat_id: int) -> asyncio.Lock:
        lock = self._chat_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[chat_id] = lock
        return lock

    def get_thread_for_chat(self, chat_id: int) -> str | None:
        return self._state.get("chat_threads", {}).get(str(chat_id))

    def set_thread_for_chat(self, chat_id: int, thread_id: str) -> None:
        self._state.setdefault("chat_threads", {})[str(chat_id)] = thread_id
        _save_state(self._state)

    def get_thread_title(self, thread_id: str) -> str | None:
        titles = self._state.get("thread_titles") or {}
        title = titles.get(thread_id)
        return title if isinstance(title, str) and title.strip() else None

    def set_thread_title(self, thread_id: str, title: str) -> None:
        clean = title.strip()
        if not clean:
            return
        self._state.setdefault("thread_titles", {})[thread_id] = clean
        _save_state(self._state)

    def get_panel_message_id(self, chat_id: int) -> int | None:
        panels = self._state.get("chat_panels") or {}
        mid = panels.get(str(chat_id))
        if isinstance(mid, int):
            return mid
        if isinstance(mid, str) and mid.isdigit():
            return int(mid)
        return None

    def set_panel_message_id(self, chat_id: int, message_id: int) -> None:
        self._state.setdefault("chat_panels", {})[str(chat_id)] = int(message_id)
        _save_state(self._state)

    def get_selected_model_for_chat(self, chat_id: int) -> str | None:
        models = self._state.get("chat_models") or {}
        raw = models.get(str(chat_id))
        return _as_clean_str(raw)

    def set_selected_model_for_chat(self, chat_id: int, model: str | None) -> None:
        models = self._state.setdefault("chat_models", {})
        key = str(chat_id)
        clean = _as_clean_str(model)
        if clean is None:
            models.pop(key, None)
        else:
            models[key] = clean
        _save_state(self._state)

    def get_selected_effort_for_chat(self, chat_id: int) -> str | None:
        efforts = self._state.get("chat_efforts") or {}
        raw = efforts.get(str(chat_id))
        clean = _as_clean_str(raw)
        if clean is None:
            return None
        return clean.lower()

    def set_selected_effort_for_chat(self, chat_id: int, effort: str | None) -> None:
        efforts = self._state.setdefault("chat_efforts", {})
        key = str(chat_id)
        clean = _as_clean_str(effort)
        if clean is None:
            efforts.pop(key, None)
        else:
            efforts[key] = clean.lower()
        _save_state(self._state)

    def get_selected_permission_profile_for_chat(self, chat_id: int) -> str | None:
        profiles = self._state.get("chat_permissions") or {}
        raw = _as_clean_str(profiles.get(str(chat_id)))
        if raw is None:
            return None
        if raw not in PERMISSION_PROFILES:
            return None
        return raw

    def set_selected_permission_profile_for_chat(self, chat_id: int, profile: str | None) -> None:
        profiles = self._state.setdefault("chat_permissions", {})
        key = str(chat_id)
        clean = _as_clean_str(profile)
        if clean is None:
            profiles.pop(key, None)
            _save_state(self._state)
            return
        if clean not in PERMISSION_PROFILES:
            return
        profiles[key] = clean
        _save_state(self._state)

    def _effective_permission_profile_key(self, chat_id: int) -> str:
        selected = self.get_selected_permission_profile_for_chat(chat_id)
        if selected:
            return selected
        return DEFAULT_PERMISSION_PROFILE

    def _effective_permission_profile(self, chat_id: int) -> dict[str, Any]:
        key = self._effective_permission_profile_key(chat_id)
        value = PERMISSION_PROFILES.get(key)
        if isinstance(value, dict):
            return value
        return PERMISSION_PROFILES[DEFAULT_PERMISSION_PROFILE]

    def _permission_profile_status(self, chat_id: int) -> tuple[str, str, str]:
        key = self._effective_permission_profile_key(chat_id)
        selected = self.get_selected_permission_profile_for_chat(chat_id)
        profile = self._effective_permission_profile(chat_id)
        label = _as_clean_str(profile.get("label")) or key
        source = "selected" if selected else "default"
        return (key, label, source)

    def _sandbox_label_from_type(self, sandbox_type: str | None) -> str:
        return {
            "workspaceWrite": "workspace-write",
            "readOnly": "read-only",
            "dangerFullAccess": "danger-full-access",
            "externalSandbox": "external-sandbox",
        }.get(_as_clean_str(sandbox_type) or "", _as_clean_str(sandbox_type) or "read-only")

    def _effective_sandbox_mode_for_chat(self, chat_id: int) -> str:
        profile = self._effective_permission_profile(chat_id)
        sandbox_type = _as_clean_str(profile.get("sandbox_type")) or self._settings.codex_sandbox_type
        return self._sandbox_label_from_type(sandbox_type)

    def _effective_approval_policy_for_chat(self, chat_id: int) -> str:
        profile = self._effective_permission_profile(chat_id)
        approval = _as_clean_str(profile.get("approval_policy"))
        if approval:
            return approval
        return self._settings.codex_approval_policy or "never"

    def _effective_network_access_for_chat(self, chat_id: int) -> bool:
        profile = self._effective_permission_profile(chat_id)
        value = profile.get("network_access")
        if isinstance(value, bool):
            return value
        return self._settings.codex_network_access

    async def _refresh_app_config(self, *, force: bool = False, max_age_s: float = 60.0) -> dict[str, Any] | None:
        now = time.monotonic()
        if (
            not force
            and self._app_config_cache is not None
            and now - self._app_config_fetched_at < max_age_s
        ):
            return self._app_config_cache

        async with self._app_config_lock:
            now = time.monotonic()
            if (
                not force
                and self._app_config_cache is not None
                and now - self._app_config_fetched_at < max_age_s
            ):
                return self._app_config_cache

            try:
                res = await self._codex.config_read(cwd=self._settings.codex_cwd)
            except Exception:
                return self._app_config_cache

            cfg = res.get("config") if isinstance(res, dict) else None
            if isinstance(cfg, dict):
                self._app_config_cache = cfg
                self._app_config_fetched_at = time.monotonic()
            return self._app_config_cache

    def _app_default_summary(self) -> tuple[str | None, str | None, str | None]:
        cfg = self._app_config_cache if isinstance(self._app_config_cache, dict) else None
        if not cfg:
            return (None, None, None)
        model = _as_clean_str(cfg.get("model"))
        sandbox = _as_clean_str(cfg.get("sandbox_mode"))
        approval = _as_clean_str(cfg.get("approval_policy"))
        return (model, sandbox, approval)

    def _app_default_effort(self) -> str | None:
        cfg = self._app_config_cache if isinstance(self._app_config_cache, dict) else None
        if not cfg:
            return None
        effort = _as_clean_str(cfg.get("model_reasoning_effort"))
        return effort.lower() if effort else None

    def _effective_model_id_for_chat(self, chat_id: int) -> str | None:
        selected_model = self.get_selected_model_for_chat(chat_id)
        if selected_model:
            return selected_model
        default_model, _default_sandbox, _default_approval = self._app_default_summary()
        return default_model

    def _effective_effort_summary(self, chat_id: int, model_id: str | None) -> tuple[str | None, str]:
        selected_effort = self.get_selected_effort_for_chat(chat_id)
        app_default_effort = self._app_default_effort()
        model_default_effort = self._default_effort_for_model(model_id)
        supported = self._supported_efforts_for_model(model_id)

        if selected_effort:
            if not supported or selected_effort in supported:
                return (selected_effort, "selected")
            return (None, "model default")

        if app_default_effort and (not supported or app_default_effort in supported):
            return (app_default_effort, "app default")
        if model_default_effort:
            return (model_default_effort, "model default")
        return (None, "default")

    def _turn_config_summary(self, chat_id: int) -> tuple[str, str, str, str, str | None, str]:
        selected_model = self.get_selected_model_for_chat(chat_id)
        default_model, _default_sandbox, default_approval = self._app_default_summary()
        if selected_model:
            model = selected_model
            model_source = "selected"
        elif default_model:
            model = default_model
            model_source = "app default"
        else:
            model = "(default)"
            model_source = "provider default"
        sandbox = self._effective_sandbox_mode_for_chat(chat_id)
        approval = self._effective_approval_policy_for_chat(chat_id) or default_approval or "never"
        effort, effort_source = self._effective_effort_summary(chat_id, selected_model or default_model)
        return (model, sandbox, approval, model_source, effort, effort_source)

    async def _refresh_models(self, *, force: bool = False, max_age_s: float = 300.0) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force and self._models_cache and now - self._models_fetched_at < max_age_s:
            return self._models_cache

        async with self._models_lock:
            now = time.monotonic()
            if not force and self._models_cache and now - self._models_fetched_at < max_age_s:
                return self._models_cache

            cursor: str | None = None
            collected: list[dict[str, Any]] = []
            seen: set[str] = set()

            for _ in range(5):
                try:
                    res = await self._codex.model_list(cursor=cursor, limit=50)
                except Exception:
                    break
                data = res.get("data")
                if not isinstance(data, list):
                    break

                for item in data:
                    if not isinstance(item, dict):
                        continue
                    model_id = _as_clean_str(item.get("id"))
                    if model_id is None or model_id in seen:
                        continue
                    seen.add(model_id)
                    collected.append(item)

                cursor = _as_clean_str(res.get("nextCursor"))
                if not cursor:
                    break

            if collected:
                self._models_cache = collected
                self._models_fetched_at = time.monotonic()
            return self._models_cache

    def _find_model_meta(self, model_id: str | None) -> dict[str, Any] | None:
        key = _as_clean_str(model_id)
        if key is None:
            return None
        for item in self._models_cache:
            if not isinstance(item, dict):
                continue
            item_id = _as_clean_str(item.get("id"))
            if item_id == key:
                return item
        return None

    def _supported_efforts_for_model(self, model_id: str | None) -> list[str]:
        meta = self._find_model_meta(model_id)
        if meta is None:
            return []
        raw = meta.get("supportedReasoningEfforts")
        if not isinstance(raw, list):
            return []
        out: list[str] = []
        seen: set[str] = set()
        for entry in raw:
            if isinstance(entry, dict):
                eff = _as_clean_str(entry.get("reasoningEffort"))
            else:
                eff = _as_clean_str(entry)
            if eff is None:
                continue
            eff = eff.lower()
            if eff in seen:
                continue
            seen.add(eff)
            out.append(eff)
        return out

    def _default_effort_for_model(self, model_id: str | None) -> str | None:
        meta = self._find_model_meta(model_id)
        if meta is None:
            return None
        raw = _as_clean_str(meta.get("defaultReasoningEffort"))
        return raw.lower() if raw else None

    def _thread_belongs_to_repo(self, thread: dict[str, Any]) -> bool:
        repo_origin = self._repo.origin_normalized
        if repo_origin:
            git_info = thread.get("gitInfo")
            if isinstance(git_info, dict):
                origin_url = git_info.get("originUrl")
                if isinstance(origin_url, str) and origin_url.strip():
                    if _normalize_git_origin(origin_url) == repo_origin:
                        return True

        cwd = thread.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            try:
                thread_cwd = Path(cwd)
                if _is_path_under(self._repo.root, thread_cwd):
                    return True
            except Exception:
                pass

        return False

    def _thread_display_title(self, thread: dict[str, Any]) -> str:
        thread_id = thread.get("id")
        if isinstance(thread_id, str):
            title = self.get_thread_title(thread_id)
            if title:
                return title

        preview = thread.get("preview")
        if isinstance(preview, str) and preview.strip():
            return preview.strip()
        return "Untitled session"

    async def list_repo_threads(
        self,
        *,
        archived: bool | None,
        query: str | None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        cursor: str | None = None
        collected: list[dict[str, Any]] = []
        remaining = max(0, limit)

        while remaining > 0:
            # Keep response payloads small so thread/list pages stay responsive.
            page_size = min(20, remaining)
            try:
                res = await asyncio.wait_for(
                    self._codex.thread_list(
                        archived=archived,
                        cursor=cursor,
                        limit=page_size,
                        sort_key="updated_at",
                        source_kinds=DEFAULT_THREAD_SOURCE_KINDS,
                    ),
                    timeout=12.0,
                )
            except asyncio.TimeoutError as e:
                if self._settings.codex_log_stderr:
                    print(
                        f"[tele-codex] thread/list timeout archived={archived} "
                        f"cursor={'yes' if cursor else 'no'} limit={page_size}"
                    )
                raise TimeoutError("Timed out while loading sessions from Codex.") from e
            data = res.get("data")
            if not isinstance(data, list):
                break

            for t in data:
                if isinstance(t, dict):
                    collected.append(t)
            cursor = res.get("nextCursor") if isinstance(res, dict) else None
            if not cursor:
                break
            remaining = limit - len(collected)

        filtered = [t for t in collected if self._thread_belongs_to_repo(t)]
        if query:
            q = query.strip().lower()
            if q:
                filtered = [
                    t
                    for t in filtered
                    if q in self._thread_display_title(t).lower()
                    or (isinstance(t.get("preview"), str) and q in t.get("preview", "").lower())
                ]

        filtered.sort(key=lambda t: _as_int(t.get("updatedAt")), reverse=True)
        for t in filtered:
            tid = t.get("id")
            if isinstance(tid, str):
                self._thread_cache[tid] = t
        return filtered

    async def new_thread_for_chat(self, chat_id: int) -> str:
        profile = self._effective_permission_profile(chat_id)
        sandbox_type = _as_clean_str(profile.get("sandbox_type")) or self._settings.codex_sandbox_type
        approval_policy = self._effective_approval_policy_for_chat(chat_id)
        thread_id = await self._codex.start_thread(
            model=self.get_selected_model_for_chat(chat_id),
            sandbox_type=sandbox_type,
            approval_policy=approval_policy,
        )
        self.set_thread_for_chat(chat_id, thread_id)
        return thread_id

    async def ensure_thread_for_chat(self, chat_id: int) -> str:
        existing = self.get_thread_for_chat(chat_id)
        if existing:
            try:
                await self._codex.ensure_thread(existing)
                return existing
            except Exception:
                pass
        return await self.new_thread_for_chat(chat_id)

    async def _prompt_approval(
        self, approval_key: str, method: str, thread_id: str, params: dict[str, Any] | None
    ) -> str:
        chat_id: int | None = None
        for chat_id_str, thr in (self._state.get("chat_threads", {}) or {}).items():
            if thr == thread_id:
                chat_id = int(chat_id_str)
                break
        if chat_id is None:
            return "decline"

        fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._pending_approvals[approval_key] = PendingApproval(
            decision_fut=fut, chat_id=chat_id, method=method, params=params
        )
        try:
            return await asyncio.wait_for(fut, timeout=15 * 60)
        except asyncio.TimeoutError:
            return "decline"
        finally:
            self._pending_approvals.pop(approval_key, None)

    def _is_allowed(self, update: Update) -> bool:
        user = update.effective_user
        return bool(user and user.id in self._settings.allowed_user_ids)
