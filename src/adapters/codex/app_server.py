from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from src.adapters.codex.jsonrpc import JsonRpcError, JsonRpcProcess
from src.adapters.config.env import Settings
from src.shared.utils import _truncate


@dataclass
class TurnSession:
    thread_id: str
    turn_id: str
    status: str | None = None
    error: str | None = None
    agent_text: str = ""
    done: asyncio.Event = field(default_factory=asyncio.Event)
    events: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)


class CodexAppServer:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._rpc = JsonRpcProcess([settings.codex_bin, "app-server"], log_stderr=settings.codex_log_stderr)
        self._rpc.add_notification_handler(self._on_notification)
        self._rpc.set_server_request_handler(self._on_server_request)

        self._initialized = False
        self._loaded_threads: set[str] = set()

        self._turn_sessions: dict[tuple[str, str], TurnSession] = {}
        self._file_change_items_by_id: dict[str, dict[str, Any]] = {}
        self._approval_prompter: (
            callable[[str, str, str, dict[str, Any] | None], asyncio.Future[str]] | None
        ) = None

    def set_approval_prompter(
        self,
        prompter: callable[[str, str, str, dict[str, Any] | None], asyncio.Future[str]],
    ) -> None:
        self._approval_prompter = prompter

    async def start(self) -> None:
        await self._rpc.start()
        if self._initialized:
            return
        await self._rpc.request(
            "initialize",
            {
                "clientInfo": {
                    "name": "tele-codex",
                    "title": "Tele-Codex Telegram Bot",
                    "version": "0.1.0",
                }
            },
        )
        await self._rpc.notify("initialized")
        self._initialized = True

    async def close(self) -> None:
        await self._rpc.close()

    def process_pid(self) -> int | None:
        return self._rpc.pid()

    def process_is_running(self) -> bool:
        return self._rpc.is_running()

    def loaded_threads_count(self) -> int:
        return len(self._loaded_threads)

    def active_turns_count(self) -> int:
        return sum(1 for s in self._turn_sessions.values() if not s.done.is_set())

    async def account_read(self, *, refresh_token: bool = False) -> dict[str, Any]:
        res = await self._rpc.request("account/read", {"refreshToken": refresh_token})
        return res if isinstance(res, dict) else {"raw": res}

    async def rate_limits_read(self) -> dict[str, Any]:
        res = await self._rpc.request("account/rateLimits/read")
        return res if isinstance(res, dict) else {"raw": res}

    async def model_list(self, *, cursor: str | None = None, limit: int | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if cursor is not None:
            params["cursor"] = cursor
        if limit is not None:
            params["limit"] = limit
        res = await self._rpc.request("model/list", params if params else None)
        return res if isinstance(res, dict) else {"raw": res}

    async def config_read(self, *, cwd: str | None = None, include_layers: bool = False) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if cwd is not None:
            params["cwd"] = cwd
        if include_layers:
            params["includeLayers"] = True
        res = await self._rpc.request("config/read", params if params else None)
        return res if isinstance(res, dict) else {"raw": res}

    async def thread_list(
        self,
        *,
        archived: bool | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        sort_key: str | None = None,
        source_kinds: list[str] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if archived is not None:
            params["archived"] = archived
        if cursor is not None:
            params["cursor"] = cursor
        if limit is not None:
            params["limit"] = limit
        if sort_key is not None:
            params["sortKey"] = sort_key
        if source_kinds is not None:
            params["sourceKinds"] = source_kinds
        res = await self._rpc.request("thread/list", params if params else None)
        return res if isinstance(res, dict) else {"raw": res}

    async def thread_set_name(self, thread_id: str, name: str) -> None:
        await self._rpc.request("thread/name/set", {"threadId": thread_id, "name": name})

    async def turn_interrupt(self, thread_id: str, turn_id: str) -> None:
        await self._rpc.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})

    async def ensure_thread(self, thread_id: str) -> None:
        if thread_id in self._loaded_threads:
            return
        await self._rpc.request(
            "thread/resume",
            {
                "threadId": thread_id,
            },
        )
        self._loaded_threads.add(thread_id)

    async def start_thread(
        self,
        *,
        model: str | None = None,
        sandbox_type: str | None = None,
        approval_policy: str | None = None,
    ) -> str:
        resolved_approval = approval_policy or self._settings.codex_approval_policy
        params: dict[str, Any] = {
            "cwd": self._settings.codex_cwd,
            "approvalPolicy": resolved_approval,
        }
        if model:
            params["model"] = model

        resolved_sandbox = sandbox_type or self._settings.codex_sandbox_type
        sandbox_mode = {
            "workspaceWrite": "workspace-write",
            "readOnly": "read-only",
            "dangerFullAccess": "danger-full-access",
            "externalSandbox": None,
        }.get(resolved_sandbox)
        if sandbox_mode:
            params["sandbox"] = sandbox_mode

        res = await self._rpc.request("thread/start", params)
        thread_id = res["thread"]["id"]
        self._loaded_threads.add(thread_id)
        return thread_id

    def _build_sandbox_policy(
        self,
        *,
        sandbox_type: str | None = None,
        network_access: bool | None = None,
    ) -> dict[str, Any]:
        t = sandbox_type or self._settings.codex_sandbox_type
        network = self._settings.codex_network_access if network_access is None else network_access
        if t == "workspaceWrite":
            return {
                "type": "workspaceWrite",
                "writableRoots": self._settings.codex_writable_roots,
                "networkAccess": network,
            }
        if t == "readOnly":
            return {"type": "readOnly"}
        if t == "dangerFullAccess":
            return {"type": "dangerFullAccess"}
        if t == "externalSandbox":
            return {
                "type": "externalSandbox",
                "networkAccess": "enabled" if network else "restricted",
            }
        return {"type": "readOnly"}

    async def start_turn(
        self,
        thread_id: str,
        text: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        sandbox_type: str | None = None,
        approval_policy: str | None = None,
        network_access: bool | None = None,
    ) -> TurnSession:
        return await self.start_turn_inputs(
            thread_id,
            [{"type": "text", "text": text}],
            model=model,
            effort=effort,
            sandbox_type=sandbox_type,
            approval_policy=approval_policy,
            network_access=network_access,
        )

    async def start_turn_inputs(
        self,
        thread_id: str,
        input_items: list[dict[str, Any]],
        *,
        model: str | None = None,
        effort: str | None = None,
        sandbox_type: str | None = None,
        approval_policy: str | None = None,
        network_access: bool | None = None,
    ) -> TurnSession:
        sandbox_policy = self._build_sandbox_policy(
            sandbox_type=sandbox_type,
            network_access=network_access,
        )
        resolved_approval = approval_policy or self._settings.codex_approval_policy
        clean_items: list[dict[str, Any]] = []
        for item in input_items:
            if isinstance(item, dict):
                clean_items.append(item)
        if not clean_items:
            raise ValueError("turn input cannot be empty")
        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": clean_items,
            "cwd": self._settings.codex_cwd,
            "approvalPolicy": resolved_approval,
            "sandboxPolicy": sandbox_policy,
        }
        if model:
            params["model"] = model
        if effort:
            params["effort"] = effort

        res = await self._rpc.request("turn/start", params)
        turn = res["turn"]
        session = self._get_or_create_turn_session(thread_id, turn["id"])
        return session

    async def start_review(
        self,
        thread_id: str,
        *,
        target: dict[str, Any] | None = None,
        delivery: str = "inline",
    ) -> TurnSession:
        params: dict[str, Any] = {
            "threadId": thread_id,
            "delivery": delivery,
            "target": target or {"type": "uncommittedChanges"},
        }
        res = await self._rpc.request("review/start", params)
        turn = res["turn"]
        review_thread_id = res.get("reviewThreadId")
        effective_thread_id = (
            review_thread_id
            if isinstance(review_thread_id, str) and review_thread_id.strip()
            else thread_id
        )
        self._loaded_threads.add(effective_thread_id)
        session = self._get_or_create_turn_session(effective_thread_id, turn["id"])
        return session

    def _get_or_create_turn_session(self, thread_id: str, turn_id: str) -> TurnSession:
        session = self._turn_sessions.get((thread_id, turn_id))
        if session is None:
            session = TurnSession(thread_id=thread_id, turn_id=turn_id)
            self._turn_sessions[(thread_id, turn_id)] = session
        return session

    def _queue_progress(self, thread_id: str, turn_id: str, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        session = self._get_or_create_turn_session(thread_id, turn_id)
        session.events.put_nowait({"type": "progress", "text": clean})

    def _summarize_item_progress(self, item: dict[str, Any], *, started: bool) -> str | None:
        item_type = item.get("type")
        if not isinstance(item_type, str):
            return None

        if started:
            if item_type == "reasoning":
                return "Reasoning..."
            if item_type == "agentMessage":
                return "Drafting response..."
            if item_type == "commandExecution":
                command = item.get("command")
                if isinstance(command, str) and command.strip():
                    return f"Running command: {_truncate(command, 88)}"
                return "Running command..."
            if item_type == "fileChange":
                changes = item.get("changes")
                if isinstance(changes, list) and changes:
                    return f"Preparing file changes ({len(changes)} files)..."
                return "Preparing file changes..."
            if item_type == "webSearch":
                query = item.get("query")
                if isinstance(query, str) and query.strip():
                    return f"Searching web: {_truncate(query, 72)}"
                return "Searching web..."
            if item_type == "mcpToolCall":
                server = item.get("server")
                tool = item.get("tool")
                if isinstance(server, str) and isinstance(tool, str):
                    return f"Calling tool: {server}/{tool}..."
                if isinstance(tool, str):
                    return f"Calling tool: {tool}..."
                return "Calling MCP tool..."
            if item_type == "collabAgentToolCall":
                tool = item.get("tool")
                if isinstance(tool, str) and tool:
                    return f"Running collaborator action: {tool}..."
                return "Running collaborator action..."
            if item_type == "enteredReviewMode":
                return "Running code review..."
            if item_type == "contextCompaction":
                return "Compacting context..."
            return None

        if item_type == "commandExecution":
            status = item.get("status")
            exit_code = item.get("exitCode")
            if status == "failed":
                if isinstance(exit_code, int):
                    return f"Command failed (exit {exit_code})."
                return "Command failed."
            if status == "declined":
                return "Command was declined."
            if isinstance(exit_code, int):
                return f"Command finished (exit {exit_code})."
            return "Command finished."
        if item_type == "fileChange":
            status = item.get("status")
            if status == "failed":
                return "File changes failed."
            if status == "declined":
                return "File changes were declined."
            changes = item.get("changes")
            if isinstance(changes, list) and changes:
                return f"Applied file changes ({len(changes)} files)."
            return "Applied file changes."
        if item_type == "mcpToolCall":
            status = item.get("status")
            if status == "failed":
                return "Tool call failed."
            return "Tool call finished."
        if item_type == "exitedReviewMode":
            return "Code review completed."
        if item_type == "reasoning":
            return "Reasoning complete."
        return None

    def _on_notification(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "turn/started":
            thread_id = params.get("threadId")
            turn = params.get("turn") or {}
            turn_id = turn.get("id")
            if not isinstance(thread_id, str) or not isinstance(turn_id, str):
                return
            self._get_or_create_turn_session(thread_id, turn_id)
            self._queue_progress(thread_id, turn_id, "Turn started.")
            return

        if method == "item/started":
            thread_id = params.get("threadId")
            turn_id = params.get("turnId")
            item = params.get("item") or {}
            if item.get("type") == "fileChange" and isinstance(item.get("id"), str):
                self._file_change_items_by_id[item["id"]] = item
            if isinstance(thread_id, str) and isinstance(turn_id, str):
                summary = self._summarize_item_progress(item, started=True)
                if summary:
                    self._queue_progress(thread_id, turn_id, summary)
            return

        if method == "item/agentMessage/delta":
            thread_id = params.get("threadId")
            turn_id = params.get("turnId")
            delta = params.get("delta", "")
            if not isinstance(thread_id, str) or not isinstance(turn_id, str) or not delta:
                return
            session = self._get_or_create_turn_session(thread_id, turn_id)
            session.agent_text += delta
            session.events.put_nowait({"type": "agent_delta", "text": session.agent_text})
            return

        if method == "item/completed":
            thread_id = params.get("threadId")
            turn_id = params.get("turnId")
            item = params.get("item") or {}
            if not isinstance(thread_id, str) or not isinstance(turn_id, str):
                return
            session = self._get_or_create_turn_session(thread_id, turn_id)
            if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                session.agent_text = item["text"]
                session.events.put_nowait({"type": "agent_final", "text": session.agent_text})
            else:
                summary = self._summarize_item_progress(item, started=False)
                if summary:
                    self._queue_progress(thread_id, turn_id, summary)
            return

        if method == "turn/completed":
            thread_id = params.get("threadId")
            turn = params.get("turn") or {}
            turn_id = turn.get("id")
            if not isinstance(thread_id, str) or not isinstance(turn_id, str):
                return
            session = self._get_or_create_turn_session(thread_id, turn_id)
            session.status = turn.get("status")
            err = turn.get("error")
            if isinstance(err, dict):
                session.error = err.get("message")
            session.done.set()
            session.events.put_nowait({"type": "turn_completed", "status": session.status, "error": session.error})
            return

    async def _on_server_request(
        self, request_id: int, method: str, params: dict[str, Any] | None
    ) -> dict[str, Any]:
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            if self._approval_prompter is None:
                return {"decision": "decline"}

            thread_id = (params or {}).get("threadId") if isinstance(params, dict) else None
            if not isinstance(thread_id, str):
                return {"decision": "decline"}

            approval_key = str(request_id)
            decision = await self._approval_prompter(approval_key, method, thread_id, params)
            return {"decision": decision}

        raise JsonRpcError(-32601, f"Unsupported server request method: {method}")

    def lookup_file_change_item(self, item_id: str) -> dict[str, Any] | None:
        return self._file_change_items_by_id.get(item_id)



