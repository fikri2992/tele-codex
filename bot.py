from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


STATE_PATH = Path("data/state.json")
DEFAULT_THREAD_SOURCE_KINDS = ["cli", "vscode", "exec", "appServer"]
LIVE_SPINNER_FRAMES = ["|", "/", "-", "\\"]
IGNORED_CODEX_STDERR_SUBSTRINGS = (
    "state db missing rollout path for thread",
    "state db record_discrepancy: list_threads_with_db_fallback",
    "Falling back on rollout system",
)


def _parse_bool(value: str | None, *, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _split_csv_ints(value: str) -> set[int]:
    out: set[int] = set()
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        out.add(int(part))
    return out


def _split_csv_paths(value: str) -> list[str]:
    out: list[str] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        out.append(str(Path(part).resolve()))
    return out


def _safe_mkdir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def _load_state() -> dict[str, Any]:
    def default_state() -> dict[str, Any]:
        return {
            "chat_threads": {},
            "thread_titles": {},
            "chat_panels": {},
        }

    if not STATE_PATH.exists():
        return default_state()
    try:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return default_state()
        raw.setdefault("chat_threads", {})
        raw.setdefault("thread_titles", {})
        raw.setdefault("chat_panels", {})
        return raw
    except Exception:
        return default_state()


def _save_state(state: dict[str, Any]) -> None:
    _safe_mkdir(STATE_PATH.parent)
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


def _chunk_text(text: str, *, limit: int = 4000) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + limit, len(text))
        # Prefer splitting on a newline
        newline = text.rfind("\n", start, end)
        if newline > start + 200:
            end = newline + 1
        chunks.append(text[start:end])
        start = end
    return chunks


def _truncate(text: str, max_len: int) -> str:
    clean = text.strip()
    if len(clean) <= max_len:
        return clean
    if max_len <= 3:
        return clean[:max_len]
    return clean[: max_len - 3].rstrip() + "..."


def _mask_email(email: str) -> str:
    if "@" not in email:
        return email
    local, domain = email.split("@", 1)
    if not local:
        return f"*@{domain}"
    if len(local) == 1:
        return f"{local[0]}*@{domain}"
    if len(local) == 2:
        return f"{local[0]}*{local[1]}@{domain}"
    return f"{local[0]}***{local[-1]}@{domain}"


def _format_unix_ts(ts: int | None) -> str:
    if ts is None:
        return "unknown"
    dt = datetime.fromtimestamp(ts)
    now = datetime.now(dt.tzinfo)
    if dt.date() == now.date():
        return dt.strftime("%H:%M")
    return dt.strftime("%Y-%m-%d %H:%M")


def _format_relative_time(ts: int | None) -> str:
    if ts is None:
        return ""
    delta_s = ts - int(time.time())
    abs_s = abs(delta_s)
    if abs_s < 90:
        val = f"{abs_s}s"
    elif abs_s < 3600:
        val = f"{abs_s // 60}m"
    else:
        val = f"{abs_s // 3600}h"
    return f"in {val}" if delta_s >= 0 else f"{val} ago"


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _try_run_git(args: list[str], *, cwd: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    return out or None


def _normalize_git_origin(url: str) -> str:
    raw = url.strip()
    if not raw:
        return ""

    # Common scp-like syntax: git@github.com:owner/repo.git
    if raw.startswith("git@") and ":" in raw:
        host_part, path_part = raw.split(":", 1)
        host = host_part.split("@", 1)[-1]
        path = path_part.lstrip("/")
    else:
        parsed = urlparse(raw)
        host = parsed.netloc.split("@", 1)[-1]
        path = parsed.path.lstrip("/")
        if not host and raw and "/" in raw:
            # Fallback for non-standard strings
            parts = raw.split("/", 1)
            host = parts[0]
            path = parts[1] if len(parts) > 1 else ""

    if path.endswith(".git"):
        path = path[: -len(".git")]
    path = path.strip("/")
    host = host.strip().lower()
    path = path.strip().lower()
    return f"{host}/{path}" if host and path else raw.lower()


def _is_path_under(root: Path, candidate: Path) -> bool:
    try:
        root_resolved = root.resolve()
        cand_resolved = candidate.resolve()
        root_str = os.path.normcase(str(root_resolved))
        cand_str = os.path.normcase(str(cand_resolved))
        common = os.path.commonpath([root_str, cand_str])
        return common == root_str
    except Exception:
        return False


@dataclass(frozen=True)
class RepoInfo:
    root: Path
    origin_normalized: str | None

    @property
    def name(self) -> str:
        return self.root.name


def _detect_repo_info(cwd: str) -> RepoInfo:
    cwd_path = Path(cwd)
    root_str = _try_run_git(["rev-parse", "--show-toplevel"], cwd=cwd_path)
    root = Path(root_str) if root_str else cwd_path

    origin = _try_run_git(["config", "--get", "remote.origin.url"], cwd=root)
    origin_normalized = _normalize_git_origin(origin) if origin else None
    return RepoInfo(root=root, origin_normalized=origin_normalized)


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    allowed_user_ids: set[int]

    codex_bin: str
    codex_model: str | None
    codex_cwd: str
    codex_approval_policy: str
    codex_sandbox_type: str
    codex_writable_roots: list[str]
    codex_network_access: bool
    codex_log_stderr: bool


def _load_settings() -> Settings:
    load_dotenv()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Missing TELEGRAM_BOT_TOKEN")

    allowed_raw = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "").strip()
    if not allowed_raw:
        raise SystemExit("Missing TELEGRAM_ALLOWED_USER_IDS (recommended for safety)")
    allowed_user_ids = _split_csv_ints(allowed_raw)

    codex_bin_raw = os.environ.get("CODEX_BIN", "codex").strip() or "codex"
    codex_bin_path = Path(codex_bin_raw)
    if codex_bin_path.is_file():
        codex_bin = str(codex_bin_path.resolve())
    else:
        found = shutil.which(codex_bin_raw)
        if not found:
            raise SystemExit(
                "Codex CLI not found. Install it and ensure it's on PATH, or set CODEX_BIN to the full path "
                "(e.g. C:\\Users\\you\\AppData\\Local\\Programs\\codex\\codex.exe)."
            )
        codex_bin = found
    codex_model = os.environ.get("CODEX_MODEL")
    codex_model = codex_model.strip() if codex_model else None

    codex_cwd = os.environ.get("CODEX_CWD", "").strip()
    if not codex_cwd:
        codex_cwd = str(Path.cwd().resolve())
    else:
        codex_cwd = str(Path(codex_cwd).resolve())

    codex_approval_policy = os.environ.get("CODEX_APPROVAL_POLICY", "on-request").strip()
    if codex_approval_policy not in {"untrusted", "on-failure", "on-request", "never"}:
        raise SystemExit(
            "Invalid CODEX_APPROVAL_POLICY. Expected one of: untrusted, on-failure, on-request, never"
        )

    codex_sandbox_type = os.environ.get("CODEX_SANDBOX_TYPE", "workspaceWrite").strip()
    if codex_sandbox_type not in {"workspaceWrite", "readOnly", "dangerFullAccess", "externalSandbox"}:
        raise SystemExit(
            "Invalid CODEX_SANDBOX_TYPE. Expected one of: workspaceWrite, readOnly, dangerFullAccess, externalSandbox"
        )

    writable_roots_raw = os.environ.get("CODEX_WRITABLE_ROOTS", "").strip()
    if writable_roots_raw:
        codex_writable_roots = _split_csv_paths(writable_roots_raw)
    else:
        codex_writable_roots = [codex_cwd]

    codex_network_access = _parse_bool(os.environ.get("CODEX_NETWORK_ACCESS"), default=False)
    codex_log_stderr = _parse_bool(os.environ.get("CODEX_LOG_STDERR"), default=True)

    return Settings(
        telegram_bot_token=token,
        allowed_user_ids=allowed_user_ids,
        codex_bin=codex_bin,
        codex_model=codex_model,
        codex_cwd=codex_cwd,
        codex_approval_policy=codex_approval_policy,
        codex_sandbox_type=codex_sandbox_type,
        codex_writable_roots=codex_writable_roots,
        codex_network_access=codex_network_access,
        codex_log_stderr=codex_log_stderr,
    )


class JsonRpcError(Exception):
    def __init__(self, code: int, message: str, data: Any | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class JsonRpcProcess:
    def __init__(self, cmd: list[str], *, log_stderr: bool) -> None:
        self._cmd = cmd
        self._log_stderr = log_stderr

        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._send_lock = asyncio.Lock()

        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None

        self._notification_handlers: list[callable[[dict[str, Any]], None]] = []
        self._server_request_handler: (
            callable[[int, str, dict[str, Any] | None], asyncio.Future[dict[str, Any]]]
            | None
        ) = None

    def add_notification_handler(self, handler: callable[[dict[str, Any]], None]) -> None:
        self._notification_handlers.append(handler)

    def set_server_request_handler(
        self,
        handler: callable[[int, str, dict[str, Any] | None], asyncio.Future[dict[str, Any]]],
    ) -> None:
        self._server_request_handler = handler

    def pid(self) -> int | None:
        if self._proc is None:
            return None
        return self._proc.pid

    def returncode(self) -> int | None:
        if self._proc is None:
            return None
        return self._proc.returncode

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        if self._proc is not None:
            return

        self._proc = await asyncio.create_subprocess_exec(
            *self._cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._stdout_task = asyncio.create_task(self._read_stdout(), name="codex-jsonrpc-stdout")
        self._stderr_task = asyncio.create_task(self._read_stderr(), name="codex-jsonrpc-stderr")

    async def close(self) -> None:
        if self._proc is None:
            return
        self._proc.terminate()
        try:
            await asyncio.wait_for(self._proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            self._proc.kill()
        self._proc = None

    async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        req_id = self._next_id
        self._next_id += 1

        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut

        msg: dict[str, Any] = {"id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        await self._send(msg)
        return await fut

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"method": method}
        if params is not None:
            msg["params"] = params
        await self._send(msg)

    async def _send(self, msg: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError("Process not started")
        data = json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n"
        async with self._send_lock:
            self._proc.stdin.write(data.encode("utf-8"))
            await self._proc.stdin.drain()

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        while True:
            line = await self._proc.stdout.readline()
            if not line:
                break
            raw = line.decode("utf-8", errors="replace").strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            await self._handle_message(msg)

    async def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        while True:
            line = await self._proc.stderr.readline()
            if not line:
                break
            if self._log_stderr:
                try:
                    text = line.decode("utf-8", errors="replace").rstrip()
                except Exception:
                    text = repr(line)
                if text:
                    # Codex currently emits these during state-db fallback even when requests succeed.
                    if any(marker in text for marker in IGNORED_CODEX_STDERR_SUBSTRINGS):
                        continue
                    print(f"[codex] {text}")

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        # Response to a prior client request
        if "id" in msg and ("result" in msg or "error" in msg) and "method" not in msg:
            req_id = msg["id"]
            fut = self._pending.pop(req_id, None)
            if fut is None or fut.done():
                return
            if "error" in msg:
                err = msg["error"]
                fut.set_exception(JsonRpcError(err.get("code", -32000), err.get("message", "error"), err.get("data")))
            else:
                fut.set_result(msg.get("result"))
            return

        # Server-initiated request (approvals, dynamic tools, etc.)
        if "id" in msg and "method" in msg:
            if self._server_request_handler is None:
                await self._send(
                    {"id": msg["id"], "error": {"code": -32601, "message": "No server request handler"}}
                )
                return
            asyncio.create_task(self._handle_server_request(msg), name=f"codex-req:{msg['method']}")
            return

        # Notification
        if "method" in msg:
            for handler in list(self._notification_handlers):
                try:
                    handler(msg)
                except Exception:
                    # Avoid crashing the reader task due to handler bugs
                    continue

    async def _handle_server_request(self, msg: dict[str, Any]) -> None:
        assert self._server_request_handler is not None
        req_id = msg["id"]
        method = msg["method"]
        params = msg.get("params")
        try:
            result = await self._server_request_handler(req_id, method, params)
            await self._send({"id": req_id, "result": result})
        except JsonRpcError as e:
            payload: dict[str, Any] = {"code": e.code, "message": e.message}
            if e.data is not None:
                payload["data"] = e.data
            await self._send({"id": req_id, "error": payload})
        except Exception as e:
            await self._send({"id": req_id, "error": {"code": -32603, "message": str(e)}})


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
                    "name": "tele_codex",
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

    async def start_thread(self) -> str:
        params: dict[str, Any] = {
            "cwd": self._settings.codex_cwd,
            "approvalPolicy": self._settings.codex_approval_policy,
        }
        if self._settings.codex_model:
            params["model"] = self._settings.codex_model

        sandbox_mode = {
            "workspaceWrite": "workspace-write",
            "readOnly": "read-only",
            "dangerFullAccess": "danger-full-access",
            "externalSandbox": None,
        }.get(self._settings.codex_sandbox_type)
        if sandbox_mode:
            params["sandbox"] = sandbox_mode

        res = await self._rpc.request("thread/start", params)
        thread_id = res["thread"]["id"]
        self._loaded_threads.add(thread_id)
        return thread_id

    def _build_sandbox_policy(self) -> dict[str, Any]:
        t = self._settings.codex_sandbox_type
        if t == "workspaceWrite":
            return {
                "type": "workspaceWrite",
                "writableRoots": self._settings.codex_writable_roots,
                "networkAccess": self._settings.codex_network_access,
            }
        if t == "readOnly":
            return {"type": "readOnly"}
        if t == "dangerFullAccess":
            return {"type": "dangerFullAccess"}
        if t == "externalSandbox":
            return {
                "type": "externalSandbox",
                "networkAccess": "enabled" if self._settings.codex_network_access else "restricted",
            }
        return {"type": "readOnly"}

    async def start_turn(self, thread_id: str, text: str) -> TurnSession:
        sandbox_policy = self._build_sandbox_policy()
        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": text}],
            "cwd": self._settings.codex_cwd,
            "approvalPolicy": self._settings.codex_approval_policy,
            "sandboxPolicy": sandbox_policy,
        }
        if self._settings.codex_model:
            params["model"] = self._settings.codex_model

        res = await self._rpc.request("turn/start", params)
        turn = res["turn"]
        session = self._get_or_create_turn_session(thread_id, turn["id"])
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


@dataclass
class PendingApproval:
    decision_fut: asyncio.Future[str]
    chat_id: int
    prompt_message_id: int | None = None
    method: str | None = None
    params: dict[str, Any] | None = None


@dataclass
class ResumePickerState:
    mode: str  # active|archived|all
    query: str = ""
    page: int = 0
    message_id: int | None = None


@dataclass
class ChatInputState:
    kind: str  # resume_search|rename
    message_id: int | None = None


class TeleCodexBot:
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

        self._codex.set_approval_prompter(self._prompt_approval)

    async def start(self) -> None:
        await self._codex.start()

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
            page_size = min(50, remaining)
            res = await self._codex.thread_list(
                archived=archived,
                cursor=cursor,
                limit=page_size,
                sort_key="updated_at",
                source_kinds=DEFAULT_THREAD_SOURCE_KINDS,
            )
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

        filtered.sort(key=lambda t: int(t.get("updatedAt") or 0), reverse=True)
        for t in filtered:
            tid = t.get("id")
            if isinstance(tid, str):
                self._thread_cache[tid] = t
        return filtered

    async def new_thread_for_chat(self, chat_id: int) -> str:
        thread_id = await self._codex.start_thread()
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

    async def handle_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.effective_message.reply_text(
            "Tele-Codex commands:\n"
            "/new [title] - start a fresh session\n"
            "/resume - pick a Codex session for this repo\n"
            "/rename [title] - rename current session\n"
            "/panel - show session panel\n"
            "/thread - show current thread id\n"
            "/status - show bot + Codex status\n"
            "/stop - interrupt the active turn\n"
            "/cancel - cancel an active prompt\n"
            "/help - show this message"
        )

    async def handle_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return
        chat_id = update.effective_chat.id
        if chat_id in self._active_turns:
            await update.effective_message.reply_text("A turn is currently running. Use /stop first.")
            return
        title = " ".join(context.args).strip() if getattr(context, "args", None) else ""
        if not title:
            title = datetime.now().strftime("%Y-%m-%d %H:%M")
        async with self._get_lock(chat_id):
            thread_id = await self.new_thread_for_chat(chat_id)
            self.set_thread_title(thread_id, title)
            try:
                await self._codex.thread_set_name(thread_id, title)
            except Exception:
                pass

        await update.effective_message.reply_text(f"Started new session: {title}")
        await self._render_panel(chat_id, context.bot)

    async def handle_rename(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        thread_id = self.get_thread_for_chat(chat_id)
        if not thread_id:
            await update.effective_message.reply_text("No active session. Use /new or /resume.")
            return

        title = " ".join(context.args).strip() if getattr(context, "args", None) else ""
        if not title:
            self._chat_input[chat_id] = ChatInputState(kind="rename", message_id=None)
            await update.effective_message.reply_text("Send the new session title as your next message.\n\nUse /cancel to abort.")
            return

        self.set_thread_title(thread_id, title)
        try:
            await self._codex.thread_set_name(thread_id, title)
        except Exception:
            pass
        await update.effective_message.reply_text(f"Renamed session to: {title}")
        await self._render_panel(chat_id, context.bot)

    async def handle_thread(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return
        chat_id = update.effective_chat.id
        thread_id = self.get_thread_for_chat(chat_id)
        await update.effective_message.reply_text(thread_id or "No thread yet. Send a message or use /new.")

    async def handle_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        state = self._chat_input.pop(chat_id, None)
        if state is None:
            await update.effective_message.reply_text("Nothing to cancel.")
            return

        await update.effective_message.reply_text("Cancelled.")
        if state.kind == "resume_search" and state.message_id is not None:
            picker = self._resume_picker.get(chat_id)
            if picker is not None:
                picker.message_id = state.message_id
                await self._render_resume_picker(chat_id, context.bot, edit_message_id=state.message_id)

    async def handle_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        if chat_id in self._active_turns:
            await update.effective_message.reply_text("A turn is currently running. Use /stop first.")
            return
        query = " ".join(context.args).strip() if getattr(context, "args", None) else ""
        picker = self._resume_picker.get(chat_id)
        if picker is None:
            picker = ResumePickerState(mode="active")
            self._resume_picker[chat_id] = picker
        if query:
            picker.query = query
            picker.page = 0

        await self._render_resume_picker(chat_id, context.bot, reply_to=update.effective_message)

    async def handle_panel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return
        chat_id = update.effective_chat.id
        await self._render_panel(chat_id, context.bot, reply_to=update.effective_message)

    async def handle_ui_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        if not self._is_allowed(update):
            await query.answer("Unauthorized.", show_alert=True)
            return

        data = query.data or ""
        if not data.startswith("u:"):
            return

        chat_id = query.message.chat_id if query.message else update.effective_chat.id
        picker = self._resume_picker.get(chat_id)

        parts = data.split(":")
        # u:resume:<action>[:...]
        if len(parts) < 3:
            await query.answer()
            return
        _, scope, action, *rest = parts

        if scope == "panel":
            await query.answer()
            if query.message is None:
                return
            if action in {"new", "resume"} and chat_id in self._active_turns:
                await query.message.reply_text("A turn is currently running. Use Stop first.")
                return

            if action == "refresh":
                await self._render_panel(chat_id, context.bot, edit_message_id=query.message.message_id)
                return

            if action == "pin":
                try:
                    await context.bot.pin_chat_message(
                        chat_id=chat_id,
                        message_id=query.message.message_id,
                        disable_notification=True,
                    )
                    await query.message.reply_text("Pinned session panel.")
                except Exception as e:
                    await query.message.reply_text(f"Pin failed: {e}")
                return

            if action == "resume":
                await self._render_resume_picker(chat_id, context.bot, reply_to=query.message)
                return

            if action == "new":
                title = datetime.now().strftime("%Y-%m-%d %H:%M")
                async with self._get_lock(chat_id):
                    thread_id = await self.new_thread_for_chat(chat_id)
                    self.set_thread_title(thread_id, title)
                    try:
                        await self._codex.thread_set_name(thread_id, title)
                    except Exception:
                        pass
                await self._render_panel(chat_id, context.bot, edit_message_id=query.message.message_id)
                await query.message.reply_text(f"Started new session: {title}")
                return

            if action == "rename":
                self._chat_input[chat_id] = ChatInputState(kind="rename", message_id=None)
                await query.message.reply_text(
                    "Send the new session title as your next message.\n\nUse /cancel to abort."
                )
                return

            if action == "status":
                status_text = await self._build_status_text(chat_id)
                await query.message.reply_text(status_text)
                return

            if action == "stop":
                active = self._active_turns.get(chat_id)
                if not active:
                    await query.message.reply_text("No active turn.")
                    return
                thread_id, turn_id = active
                try:
                    await self._codex.turn_interrupt(thread_id, turn_id)
                    await query.message.reply_text("Stop requested.")
                except Exception as e:
                    await query.message.reply_text(f"Failed to stop: {e}")
                return

            return

        if scope != "resume":
            await query.answer()
            return
        if picker is None:
            picker = ResumePickerState(mode="active")
            self._resume_picker[chat_id] = picker

        picker.message_id = query.message.message_id if query.message else picker.message_id

        if action == "select" and rest:
            thread_id = rest[0]
            if chat_id in self._active_turns:
                await query.answer("A turn is currently running. Use Stop first.", show_alert=True)
                return
            await query.answer("Resuming...")
            try:
                await self._codex.ensure_thread(thread_id)
            except Exception as e:
                await query.edit_message_text(f"Failed to resume session: {e}")
                return
            self.set_thread_for_chat(chat_id, thread_id)
            await self._render_panel(chat_id, context.bot)
            title = self.get_thread_title(thread_id)
            if not title:
                cached = self._thread_cache.get(thread_id) or {}
                title = self._thread_display_title(cached) if isinstance(cached, dict) else None
            title_txt = title or "Session resumed."
            await query.edit_message_text(f"Resumed: {title_txt}")
            return

        if action in {"prev", "next"}:
            await query.answer()
            picker.page = max(0, picker.page - 1) if action == "prev" else picker.page + 1
            await self._render_resume_picker(chat_id, context.bot, edit_message_id=picker.message_id)
            return

        if action == "mode":
            await query.answer()
            picker.page = 0
            picker.mode = {"active": "archived", "archived": "all", "all": "active"}.get(picker.mode, "active")
            await self._render_resume_picker(chat_id, context.bot, edit_message_id=picker.message_id)
            return

        if action == "refresh":
            await query.answer()
            await self._render_resume_picker(chat_id, context.bot, edit_message_id=picker.message_id)
            return

        if action == "clear":
            await query.answer()
            picker.query = ""
            picker.page = 0
            await self._render_resume_picker(chat_id, context.bot, edit_message_id=picker.message_id)
            return

        if action == "search":
            await query.answer()
            self._chat_input[chat_id] = ChatInputState(kind="resume_search", message_id=picker.message_id)
            await query.edit_message_text(
                "Send a search query as your next message.\n\nUse /cancel to abort."
            )
            return

        if action == "close":
            await query.answer()
            try:
                await query.message.delete()
            except Exception:
                try:
                    await query.edit_message_text("Closed.")
                except Exception:
                    pass
            return

        await query.answer()

    async def _fetch_resume_threads(self, mode: str, query: str) -> list[dict[str, Any]]:
        if mode == "all":
            active_task = asyncio.create_task(self.list_repo_threads(archived=False, query=query))
            archived_task = asyncio.create_task(self.list_repo_threads(archived=True, query=query))
            active_res, archived_res = await asyncio.gather(active_task, archived_task, return_exceptions=True)
            merged: dict[str, dict[str, Any]] = {}
            for res in (active_res, archived_res):
                if isinstance(res, list):
                    for t in res:
                        tid = t.get("id")
                        if isinstance(tid, str):
                            merged[tid] = t
            threads = list(merged.values())
            threads.sort(key=lambda t: int(t.get("updatedAt") or 0), reverse=True)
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

        threads = await self._fetch_resume_threads(picker.mode, picker.query)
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

        if not page_threads:
            lines.append("No sessions found for this repo.")
        else:
            for idx, t in enumerate(page_threads, start=start + 1):
                title = self._thread_display_title(t)
                updated_at = t.get("updatedAt")
                rel = _format_relative_time(int(updated_at)) if isinstance(updated_at, int) and updated_at else ""
                git_short = self._thread_git_short(t)
                bits = [f"{idx}. {title}"]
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
            updated_at = t.get("updatedAt")
            rel = _format_relative_time(int(updated_at)) if isinstance(updated_at, int) and updated_at else ""
            label = title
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

        model = self._settings.codex_model or "(default)"
        running = chat_id in self._active_turns
        run_txt = "running" if running else "idle"

        lines = [
            "Tele-Codex",
            f"Repo: {self._repo.name}",
            f"Session: {session_txt}",
            f"Turn: {run_txt}",
            f"Model: {model}",
            f"Sandbox: {self._settings.codex_sandbox_type}",
            f"Approvals: {self._settings.codex_approval_policy}",
        ]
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
                InlineKeyboardButton("Rename", callback_data="u:panel:rename"),
                InlineKeyboardButton("Pin", callback_data="u:panel:pin"),
            ],
            [InlineKeyboardButton("Refresh", callback_data="u:panel:refresh")],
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

        account_task = asyncio.create_task(
            asyncio.wait_for(self._codex.account_read(refresh_token=False), timeout=8.0)
        )
        rate_task = asyncio.create_task(asyncio.wait_for(self._codex.rate_limits_read(), timeout=8.0))
        account_res, rate_res = await asyncio.gather(account_task, rate_task, return_exceptions=True)

        lines: list[str] = ["Tele-Codex status"]

        pid = self._codex.process_pid()
        running = self._codex.process_is_running()
        codex_line = f"Codex: {'running' if running else 'not running'}"
        if pid is not None:
            codex_line += f" (pid {pid})"
        lines.append(codex_line)

        model = self._settings.codex_model or "(default)"
        lines.append(f"Repo: {self._repo.name}")
        lines.append(f"Model: {model}")
        lines.append(f"CWD: {self._settings.codex_cwd}")

        sandbox = self._settings.codex_sandbox_type
        if sandbox == "workspaceWrite":
            roots = self._settings.codex_writable_roots
            roots_summary = roots[0] if roots else "(none)"
            if len(roots) > 1:
                roots_summary += f" (+{len(roots) - 1})"
            lines.append(
                f"Sandbox: {sandbox} (net={self._settings.codex_network_access}, roots={roots_summary})"
            )
        elif sandbox == "externalSandbox":
            net = "enabled" if self._settings.codex_network_access else "restricted"
            lines.append(f"Sandbox: {sandbox} (net={net})")
        else:
            lines.append(f"Sandbox: {sandbox}")

        lines.append(f"Approvals: {self._settings.codex_approval_policy}")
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

    async def handle_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        status_text = await self._build_status_text(chat_id)
        await update.effective_message.reply_text(status_text)

    async def handle_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
        active = self._active_turns.get(chat_id)
        if not active:
            await update.effective_message.reply_text("No active turn.")
            return
        thread_id, turn_id = active
        try:
            await self._codex.turn_interrupt(thread_id, turn_id)
        except Exception as e:
            await update.effective_message.reply_text(f"Failed to stop: {e}")
            return
        await update.effective_message.reply_text("Stop requested.")

    def _build_live_turn_preview(
        self,
        *,
        agent_text: str,
        status_text: str,
        started_at: float,
        frame_idx: int,
    ) -> str:
        frame = LIVE_SPINNER_FRAMES[frame_idx % len(LIVE_SPINNER_FRAMES)]
        elapsed = _format_elapsed(time.monotonic() - started_at)
        lines = [f"{frame} Working... {elapsed}", f"Status: {status_text}", ""]

        if agent_text.strip():
            preview = agent_text
            if len(preview) > 3600:
                preview = "...\n" + preview[-3600:]
            lines.append(preview)
        else:
            lines.append("Waiting for first token. Use /stop to interrupt.")
        return "\n".join(lines)

    async def _typing_pulse_loop(self, *, chat_id: int, bot: Bot, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            except Exception:
                pass
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=3.5)
            except asyncio.TimeoutError:
                continue

    async def handle_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        message = update.effective_message
        chat_id = update.effective_chat.id
        text = (message.text or "").strip()
        if not text:
            return

        pending_input = self._chat_input.get(chat_id)
        if pending_input is not None:
            if pending_input.kind == "resume_search":
                self._chat_input.pop(chat_id, None)
                picker = self._resume_picker.get(chat_id)
                if picker is None or pending_input.message_id is None:
                    await message.reply_text("No active session picker. Use /resume.")
                    return
                picker.query = text
                picker.page = 0
                await self._render_resume_picker(chat_id, context.bot, edit_message_id=pending_input.message_id)
                return
            if pending_input.kind == "rename":
                self._chat_input.pop(chat_id, None)
                thread_id = self.get_thread_for_chat(chat_id)
                if not thread_id:
                    await message.reply_text("No active session. Use /new or /resume.")
                    return
                title = text.strip()
                if not title:
                    await message.reply_text("Title cannot be empty.")
                    return
                self.set_thread_title(thread_id, title)
                try:
                    await self._codex.thread_set_name(thread_id, title)
                except Exception:
                    pass
                await message.reply_text(f"Renamed session to: {title}")
                await self._render_panel(chat_id, context.bot)
                return

        async with self._get_lock(chat_id):
            thread_id = await self.ensure_thread_for_chat(chat_id)

            try:
                await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            except Exception:
                pass

            placeholder = await message.reply_text("Received. Starting turn...")
            try:
                session = await self._codex.start_turn(thread_id, text)
            except Exception as e:
                await placeholder.edit_text(f"Failed to start turn: {e}")
                return
            self._active_turns[chat_id] = (thread_id, session.turn_id)
            try:
                await self._render_panel(chat_id, context.bot)
            except Exception:
                pass

            typing_stop = asyncio.Event()
            typing_task = asyncio.create_task(
                self._typing_pulse_loop(chat_id=chat_id, bot=context.bot, stop_event=typing_stop),
                name=f"typing-pulse:{chat_id}",
            )
            try:
                started_at = time.monotonic()
                status_text = "Turn started."
                spinner_idx = 0
                last_edit = 0.0
                last_sent = ""

                initial_text = self._build_live_turn_preview(
                    agent_text=session.agent_text,
                    status_text=status_text,
                    started_at=started_at,
                    frame_idx=spinner_idx,
                )
                spinner_idx += 1
                try:
                    await placeholder.edit_text(initial_text)
                    last_sent = initial_text
                    last_edit = time.monotonic()
                except BadRequest as e:
                    if "message is not modified" not in str(e).lower():
                        raise

                while not session.done.is_set():
                    try:
                        event = await asyncio.wait_for(session.events.get(), timeout=0.7)
                    except asyncio.TimeoutError:
                        event = None

                    now = time.monotonic()
                    should_render = False
                    if event is not None:
                        event_type = event.get("type")
                        if event_type in {"agent_delta", "agent_final"}:
                            current = event.get("text", "")
                            if isinstance(current, str) and current.strip():
                                status_text = "Streaming response..."
                            min_interval = 0.35 if event_type == "agent_final" else 0.8
                            should_render = now - last_edit >= min_interval
                        elif event_type == "progress":
                            progress_text = event.get("text", "")
                            if isinstance(progress_text, str) and progress_text.strip():
                                status_text = _truncate(progress_text, 140)
                            should_render = now - last_edit >= 0.6
                    else:
                        should_render = now - last_edit >= 2.0

                    if not should_render:
                        continue

                    preview = self._build_live_turn_preview(
                        agent_text=session.agent_text,
                        status_text=status_text,
                        started_at=started_at,
                        frame_idx=spinner_idx,
                    )
                    spinner_idx += 1
                    if preview == last_sent:
                        continue
                    try:
                        await placeholder.edit_text(preview)
                        last_edit = now
                        last_sent = preview
                    except BadRequest as e:
                        if "message is not modified" in str(e).lower():
                            continue

                final_text = session.agent_text.strip()
                if not final_text and session.error:
                    final_text = f"(Codex error) {session.error}"
                if not final_text:
                    final_text = "(No response.)"

                chunks = _chunk_text(final_text)
                try:
                    await placeholder.edit_text(chunks[0])
                except Exception:
                    await message.reply_text(chunks[0])
                for chunk in chunks[1:]:
                    await message.reply_text(chunk)
            finally:
                typing_stop.set()
                typing_task.cancel()
                await asyncio.gather(typing_task, return_exceptions=True)
                self._active_turns.pop(chat_id, None)
                try:
                    await self._render_panel(chat_id, context.bot)
                except Exception:
                    pass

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
    app.add_handler(CommandHandler("panel", tele_bot.handle_panel))
    app.add_handler(CommandHandler("cancel", tele_bot.handle_cancel))
    app.add_handler(CommandHandler("thread", tele_bot.handle_thread))
    app.add_handler(CommandHandler("status", tele_bot.handle_status))
    app.add_handler(CommandHandler("stop", tele_bot.handle_stop))
    app.add_handler(CallbackQueryHandler(tele_bot.handle_approval_callback, pattern=r"^a:"))
    app.add_handler(CallbackQueryHandler(tele_bot.handle_ui_callback, pattern=r"^u:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, tele_bot.handle_text))

    approval_task: asyncio.Task[None] | None = None
    app_initialized = False
    app_started = False
    polling_started = False

    try:
        await app.initialize()
        app_initialized = True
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


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
