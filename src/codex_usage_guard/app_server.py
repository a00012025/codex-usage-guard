"""Small asynchronous JSON-RPC client for a local Codex app-server process.

The app-server owns authentication. This client never reads or stores credentials.
It deliberately rejects server-initiated requests it cannot satisfy, including
approval requests, so an unattended guard cannot silently approve an action.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
from pathlib import Path
from typing import Any, Self


class AppServerError(RuntimeError):
    """The app-server connection or an RPC operation failed."""


class AppServer:
    """Own one ``codex app-server --stdio`` subprocess and its RPC connection."""

    def __init__(
        self,
        codex_bin: str = "codex",
        cwd: str | Path | None = None,
        server_args: tuple[str, ...] = ("app-server", "--stdio"),
    ) -> None:
        self.codex_bin = codex_bin
        self.cwd = str(cwd) if cwd is not None else None
        self.server_args = server_args
        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._notifications: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._next_id = 1
        self._closed = False
        self._failure: AppServerError | None = None

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def start(self) -> None:
        """Start Codex and complete the required initialize handshake."""
        if self._process is not None or self._closed:
            raise AppServerError("App-server connection cannot be started twice")
        try:
            self._process = await asyncio.create_subprocess_exec(
                self.codex_bin,
                *self.server_args,
                cwd=self.cwd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=os.name != "nt",
                creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0),
            )
        except OSError as exc:
            raise AppServerError(f"Cannot start Codex app-server: {exc}") from exc
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        try:
            await self.request(
                "initialize",
                {
                    "clientInfo": {
                        "name": "codex_usage_guard",
                        "title": "Codex Usage Guard",
                        "version": "0.1.0",
                    }
                },
            )
            await self.notify("initialized")
        except BaseException:
            await self.close()
            raise

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Send a request and return its JSON-RPC ``result`` object."""
        if self._process is None or self._closed:
            raise AppServerError("App-server is not running")
        if self._failure is not None:
            raise self._failure
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        rpc_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[rpc_id] = future
        message: dict[str, Any] = {"id": rpc_id, "method": method}
        if params is not None:
            message["params"] = params
        try:
            await self._write(message)
            reply = await asyncio.wait_for(future, timeout)
        except TimeoutError as exc:
            raise AppServerError(f"App-server request timed out: {method}") from exc
        finally:
            self._pending.pop(rpc_id, None)
            if not future.done():
                future.cancel()
            elif future.cancelled() is False:
                # A write failure can race with a connection failure before
                # this request starts awaiting its reply.
                future.exception()
        if "error" in reply:
            error = reply["error"]
            if isinstance(error, dict):
                code = error.get("code", "unknown")
                detail = error.get("message", "unknown error")
                raise AppServerError(f"App-server {method} failed ({code}): {detail}")
            raise AppServerError(f"App-server {method} failed: {error}")
        result = reply.get("result")
        if not isinstance(result, dict):
            raise AppServerError(f"App-server {method} returned an invalid result")
        return result

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """Send a JSON-RPC notification without waiting for a reply."""
        message: dict[str, Any] = {"method": method}
        if params is not None:
            message["params"] = params
        await self._write(message)

    async def next_notification(self, timeout: float | None = None) -> dict[str, Any]:
        """Return the next server notification, or fail if the server exits."""
        if self._failure is not None and self._notifications.empty():
            raise self._failure
        try:
            if timeout is None:
                item = await self._notifications.get()
            else:
                item = await asyncio.wait_for(self._notifications.get(), timeout)
        except TimeoutError as exc:
            raise AppServerError("Timed out waiting for an app-server notification") from exc
        if item is None:
            self._notifications.put_nowait(None)
            raise self._failure or AppServerError("App-server connection closed")
        return item

    async def close(self) -> None:
        """Terminate the owned app-server process tree."""
        if self._closed:
            return
        self._closed = True
        process = self._process
        if process is not None:
            if os.name == "nt":
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(process.pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await killer.wait()
            else:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(process.wait(), 2.0)
            except TimeoutError:
                if os.name != "nt":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                elif process.returncode is None:
                    process.kill()
                await process.wait()
        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._fail(AppServerError("App-server connection closed"))

    async def _write(self, message: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None or self._closed:
            raise AppServerError("App-server is not running")
        if self._failure is not None:
            raise self._failure
        payload = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                process.stdin.write(payload)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                error = AppServerError("App-server connection was lost")
                self._fail(error)
                raise error from exc

    async def _read_stdout(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        try:
            while line := await self._process.stdout.readline():
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeDecodeError) as exc:
                    raise AppServerError("App-server sent invalid JSON") from exc
                if not isinstance(message, dict):
                    raise AppServerError("App-server sent a non-object JSON message")
                rpc_id = message.get("id")
                if rpc_id is not None and "method" not in message:
                    future = self._pending.get(rpc_id)
                    if future is not None and not future.done():
                        future.set_result(message)
                elif rpc_id is not None and isinstance(message.get("method"), str):
                    # An unattended client must never grant a permission request.
                    method = message["method"]
                    if method in {
                        "item/commandExecution/requestApproval",
                        "item/fileChange/requestApproval",
                    }:
                        await self._write({"id": rpc_id, "result": {"decision": "decline"}})
                    elif method == "mcpServer/elicitation/request":
                        await self._write(
                            {"id": rpc_id, "result": {"action": "decline", "content": None}}
                        )
                    else:
                        await self._write(
                            {
                                "id": rpc_id,
                                "error": {
                                    "code": -32601,
                                    "message": "Unsupported by codex-usage-guard",
                                },
                            }
                        )
                elif isinstance(message.get("method"), str):
                    self._notifications.put_nowait(message)
                else:
                    raise AppServerError("App-server sent an invalid JSON-RPC message")
            if not self._closed:
                raise AppServerError("App-server exited unexpectedly")
        except asyncio.CancelledError:
            raise
        except AppServerError as exc:
            self._fail(exc)
        except (OSError, RuntimeError, TypeError) as exc:
            self._fail(AppServerError(f"App-server stream failed: {type(exc).__name__}"))

    async def _drain_stderr(self) -> None:
        assert self._process is not None and self._process.stderr is not None
        while await self._process.stderr.read(8192):
            pass

    def _fail(self, error: AppServerError) -> None:
        if self._failure is not None:
            return
        self._failure = error
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._notifications.put_nowait(None)
