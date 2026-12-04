"""JSON-RPC client for an existing Codex app-server Unix WebSocket socket."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Self

from websockets.asyncio.client import ClientConnection, unix_connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from codex_usage_guard.app_server import AppServerError


async def daemon_socket(codex_bin: str) -> Path:
    """Ask the CLI for its running managed daemon's control socket."""
    process = await asyncio.create_subprocess_exec(
        codex_bin,
        "app-server",
        "daemon",
        "version",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 10)
    except TimeoutError as exc:
        process.kill()
        await process.wait()
        raise AppServerError("Timed out finding the Codex shared app-server") from exc
    if process.returncode != 0:
        raise AppServerError("Codex shared app-server daemon is unavailable")
    try:
        payload = json.loads(output)
    except ValueError as exc:
        raise AppServerError("Codex daemon returned invalid status JSON") from exc
    socket = payload.get("socketPath")
    if payload.get("status") != "running" or not isinstance(socket, str):
        raise AppServerError("Codex shared app-server daemon is not running")
    return Path(socket)


class SocketAppServer:
    """Connect to the server that already owns a live Codex thread."""

    def __init__(self, socket: str | Path) -> None:
        self.socket = str(socket)
        self._connection: ClientConnection | None = None
        self._reader: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._notifications: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._next_id = 1
        self._failure: AppServerError | None = None

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def start(self) -> None:
        try:
            self._connection = await unix_connect(
                path=self.socket, open_timeout=10, close_timeout=1
            )
        except (OSError, TimeoutError, InvalidHandshake) as exc:
            raise AppServerError(f"Cannot connect to Codex app-server socket: {exc}") from exc
        self._reader = asyncio.create_task(self._read())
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
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 30.0
    ) -> dict[str, Any]:
        if self._connection is None or self._failure is not None:
            raise self._failure or AppServerError("Codex socket is closed")
        rpc_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[rpc_id] = future
        message: dict[str, Any] = {"id": rpc_id, "method": method, "params": params or {}}
        try:
            await self._connection.send(json.dumps(message))
            reply = await asyncio.wait_for(future, timeout)
        except TimeoutError as exc:
            raise AppServerError(f"Codex socket request timed out: {method}") from exc
        except ConnectionClosed as exc:
            raise AppServerError("Codex socket closed during a request") from exc
        finally:
            self._pending.pop(rpc_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()
        if "error" in reply:
            error = reply["error"]
            raise AppServerError(f"Codex socket {method} failed: {error}")
        result = reply.get("result")
        if not isinstance(result, dict):
            raise AppServerError(f"Codex socket {method} returned an invalid result")
        return result

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        if self._connection is None:
            raise AppServerError("Codex socket is closed")
        message: dict[str, Any] = {"method": method}
        if params is not None:
            message["params"] = params
        try:
            await self._connection.send(json.dumps(message))
        except ConnectionClosed as exc:
            raise AppServerError("Codex socket closed while sending a notification") from exc

    async def next_notification(self, timeout: float | None = None) -> dict[str, Any]:
        try:
            if timeout is None:
                item = await self._notifications.get()
            else:
                item = await asyncio.wait_for(self._notifications.get(), timeout)
        except TimeoutError as exc:
            raise AppServerError("Timed out waiting for an app-server notification") from exc
        if item is None:
            raise self._failure or AppServerError("Codex socket closed")
        return item

    async def close(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except asyncio.CancelledError:
                pass
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    async def _read(self) -> None:
        assert self._connection is not None
        try:
            async for raw in self._connection:
                message = json.loads(raw)
                if not isinstance(message, dict):
                    raise AppServerError("Codex socket sent a non-object message")
                rpc_id = message.get("id")
                if rpc_id is not None and "method" not in message:
                    future = self._pending.get(rpc_id)
                    if future is not None and not future.done():
                        future.set_result(message)
                elif rpc_id is not None:
                    # The watcher never grants approval or handles product requests.
                    await self._connection.send(
                        json.dumps(
                            {
                                "id": rpc_id,
                                "error": {"code": -32601, "message": "Unsupported by watcher"},
                            }
                        )
                    )
                else:
                    self._notifications.put_nowait(message)
            self._fail(AppServerError("Codex socket closed"))
        except asyncio.CancelledError:
            raise
        except (AppServerError, OSError, RuntimeError, ValueError, ConnectionClosed) as exc:
            self._fail(AppServerError(f"Codex socket stream failed: {type(exc).__name__}"))

    def _fail(self, error: AppServerError) -> None:
        self._failure = error
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._notifications.put_nowait(None)
