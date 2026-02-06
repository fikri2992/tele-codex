from __future__ import annotations

import asyncio
import json
from typing import Any

from src.domain.constants import IGNORED_CODEX_STDERR_SUBSTRINGS


class JsonRpcError(Exception):
    def __init__(self, code: int, message: str, data: Any | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class JsonRpcProcess:
    def __init__(
        self,
        cmd: list[str],
        *,
        log_stderr: bool,
        stream_limit: int = 8 * 1024 * 1024,
    ) -> None:
        self._cmd = cmd
        self._log_stderr = log_stderr
        self._stream_limit = max(65536, int(stream_limit))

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
            limit=self._stream_limit,
        )
        self._stdout_task = asyncio.create_task(self._read_stdout(), name="codex-jsonrpc-stdout")
        self._stderr_task = asyncio.create_task(self._read_stderr(), name="codex-jsonrpc-stderr")

    async def close(self) -> None:
        if self._proc is None:
            return
        proc = self._proc
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

        tasks: list[asyncio.Task[None]] = []
        if self._stdout_task is not None:
            tasks.append(self._stdout_task)
        if self._stderr_task is not None:
            tasks.append(self._stderr_task)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        self._stdout_task = None
        self._stderr_task = None
        self._proc = None
        self._fail_all_pending(RuntimeError("Codex app-server connection closed"))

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
            try:
                line = await self._proc.stdout.readline()
            except ValueError as e:
                self._fail_all_pending(
                    RuntimeError(
                        "Codex app-server emitted a JSON-RPC message larger than the stream limit. "
                        f"Current limit: {self._stream_limit} bytes."
                    )
                )
                if self._log_stderr:
                    print(f"[codex] rpc stdout reader failed: {e}")
                break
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
        self._fail_all_pending(RuntimeError("Codex app-server stream closed unexpectedly"))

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

    def _fail_all_pending(self, exc: Exception) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if fut.done():
                continue
            fut.set_exception(exc)


