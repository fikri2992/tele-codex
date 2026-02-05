from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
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
    if not STATE_PATH.exists():
        return {"chat_threads": {}}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"chat_threads": {}}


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
        session = TurnSession(thread_id=thread_id, turn_id=turn["id"])
        self._turn_sessions[(thread_id, session.turn_id)] = session
        return session

    def _on_notification(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "item/started":
            item = params.get("item") or {}
            if item.get("type") == "fileChange" and isinstance(item.get("id"), str):
                self._file_change_items_by_id[item["id"]] = item
            return

        if method == "item/agentMessage/delta":
            thread_id = params.get("threadId")
            turn_id = params.get("turnId")
            delta = params.get("delta", "")
            if not thread_id or not turn_id or not delta:
                return
            session = self._turn_sessions.get((thread_id, turn_id))
            if session is None:
                return
            session.agent_text += delta
            session.events.put_nowait({"type": "agent_delta", "text": session.agent_text})
            return

        if method == "item/completed":
            thread_id = params.get("threadId")
            turn_id = params.get("turnId")
            item = params.get("item") or {}
            if not thread_id or not turn_id:
                return
            session = self._turn_sessions.get((thread_id, turn_id))
            if session is None:
                return
            if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                session.agent_text = item["text"]
                session.events.put_nowait({"type": "agent_final", "text": session.agent_text})
            return

        if method == "turn/completed":
            thread_id = params.get("threadId")
            turn = params.get("turn") or {}
            turn_id = turn.get("id")
            if not thread_id or not turn_id:
                return
            session = self._turn_sessions.get((thread_id, turn_id))
            if session is None:
                return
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


class TeleCodexBot:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._state = _load_state()
        self._codex = CodexAppServer(settings)

        self._pending_approvals: dict[str, PendingApproval] = {}
        self._chat_locks: dict[int, asyncio.Lock] = {}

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
            "/new - start a fresh Codex thread\n"
            "/thread - show current thread id\n"
            "/status - show bot + Codex status\n"
            "/help - show this message"
        )

    async def handle_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return
        chat_id = update.effective_chat.id
        async with self._get_lock(chat_id):
            thread_id = await self.new_thread_for_chat(chat_id)
        await update.effective_message.reply_text(f"Started new thread: {thread_id}")

    async def handle_thread(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return
        chat_id = update.effective_chat.id
        thread_id = self.get_thread_for_chat(chat_id)
        await update.effective_message.reply_text(thread_id or "No thread yet. Send a message or use /new.")

    async def handle_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        chat_id = update.effective_chat.id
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

        await update.effective_message.reply_text("\n".join(lines))

    async def handle_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_allowed(update):
            await update.effective_message.reply_text("Unauthorized.")
            return

        message = update.effective_message
        chat_id = update.effective_chat.id
        text = (message.text or "").strip()
        if not text:
            return

        async with self._get_lock(chat_id):
            thread_id = await self.ensure_thread_for_chat(chat_id)

            placeholder = await message.reply_text("…")
            try:
                session = await self._codex.start_turn(thread_id, text)
            except Exception as e:
                await placeholder.edit_text(f"Failed to start turn: {e}")
                return

            last_edit = 0.0
            last_sent = ""
            while not session.done.is_set():
                try:
                    event = await asyncio.wait_for(session.events.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    event = None

                now = time.monotonic()
                if event and event.get("type") in {"agent_delta", "agent_final"}:
                    current = event.get("text", "")
                    if not isinstance(current, str):
                        continue
                    if now - last_edit < 1.2 and event.get("type") != "agent_final":
                        continue
                    preview = current
                    if len(preview) > 3900:
                        preview = "…\n" + preview[-3900:]
                    if preview != last_sent:
                        try:
                            await placeholder.edit_text(preview)
                            last_edit = now
                            last_sent = preview
                        except BadRequest as e:
                            if "message is not modified" in str(e).lower():
                                pass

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

    app = Application.builder().token(settings.telegram_bot_token).build()

    app.add_handler(CommandHandler(["start", "help"], tele_bot.handle_help))
    app.add_handler(CommandHandler("new", tele_bot.handle_new))
    app.add_handler(CommandHandler("thread", tele_bot.handle_thread))
    app.add_handler(CommandHandler("status", tele_bot.handle_status))
    app.add_handler(CallbackQueryHandler(tele_bot.handle_approval_callback, pattern=r"^a:"))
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
