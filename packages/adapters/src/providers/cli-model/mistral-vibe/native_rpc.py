"""Structured stdio connection to the unmodified official Vibe app-server."""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import signal
import tempfile
from collections.abc import Awaitable, Callable
from typing import Any


class NativeRpc:
    def __init__(self, executable: str, env: dict[str, str], cwd: str,
                 tools: list[dict[str, Any]],
                 on_tool: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]):
        self.executable, self.env, self.cwd = executable, env, cwd
        self.tools, self.on_tool = tools, on_tool
        self.pending: dict[str, asyncio.Future] = {}
        self.tasks: set[asyncio.Task] = set()
        self.notifications: asyncio.Queue = asyncio.Queue()
        self.sequence = 0
        self.write_lock = asyncio.Lock()
        self.stderr_tail = ""

    async def send(self, message: dict[str, Any]) -> None:
        async with self.write_lock:
            self.process.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
            await self.process.stdin.drain()

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        self.sequence += 1
        ident = f"rakazo-{self.sequence}"
        future = asyncio.get_running_loop().create_future()
        self.pending[ident] = future
        try:
            await self.send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
            return await future
        finally:
            self.pending.pop(ident, None)

    async def start(self) -> Any:
        # initialize.clientToolDefinitions in Vibe 3.1.4 exposes tools only via
        # search/run_typescript. The official agent socket supports direct tools:
        # the model calls Rakazo's original executor without an extra model loop.
        self.socket_root = tempfile.TemporaryDirectory(prefix="rakazo-agent-")
        socket_path = pathlib.Path(self.socket_root.name) / "agent.sock"
        self.agent_server = await asyncio.start_unix_server(
            self.agent_connection, path=str(socket_path))
        socket_path.chmod(0o600)
        arguments = ["--agent-socket", str(socket_path)]
        self.process = await asyncio.create_subprocess_exec(
            self.executable, *arguments,
            cwd=self.cwd, env=self.env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        self.reader = asyncio.create_task(self._read())
        self.stderr_reader = asyncio.create_task(self._read_stderr())
        result = await self.request("initialize", {
            "clientInfo": {"name": "rakazo-native-cli", "version": "0.1.0", "entrypoint": "programmatic"},
            "capabilities": {},
        })
        await self.send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        return result

    async def agent_connection(self, reader, writer) -> None:
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            message = json.loads(await anext(self.lines(reader)))
            params = message.get("params", {})
            if message["method"] == "agent/initialize":
                result = {"protocolVersion": 2, "workspace": None, "python": None,
                          # Vibe rejects direct names that collide with its builtins
                          # (read_file, shell, etc.), even across namespaces. Export
                          # reversible aliases; never replace the original executor.
                          "tools": [dict(tool, name="rz_" + tool['name'], modelAccess="direct")
                                    for tool in self.tools],
                          "instructions": "Use the supplied rz_ tools directly; they are the original Rakazo tools, and their original executor handles actions and approvals."}
            elif message["method"] == "tools/call":
                name = params["name"].split(".", 1)[1].removeprefix("rz_")
                result = await self.on_tool({"callId": params["callbackId"],
                                             "name": "rakazo." + name,
                                             "input": params["input"]})
            else:
                raise RuntimeError("Unexpected agent socket method " + message["method"])
            reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
            writer.write((json.dumps(reply, ensure_ascii=False) + "\n").encode())
            await writer.drain()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if "message" in locals():
                writer.write((json.dumps({"jsonrpc": "2.0", "id": message.get("id"),
                    "error": {"code": -32000, "message": str(exc)}}) + "\n").encode())
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            self.tasks.discard(task)

    @staticmethod
    async def lines(reader):
        # Stream buffering is bounded by asyncio backpressure, not a transcript/frame cap.
        buffer = bytearray()
        while chunk := await reader.read(65536):
            buffer.extend(chunk)
            while (newline := buffer.find(b"\n")) >= 0:
                yield bytes(buffer[:newline])
                del buffer[:newline + 1]
        if buffer:
            yield bytes(buffer)

    async def _read_stderr(self) -> None:
        async for line in self.lines(self.process.stderr):
            self.stderr_tail = (self.stderr_tail + line.decode(errors="replace"))[-10000:]

    async def _read(self) -> None:
        error: Exception = RuntimeError("Official Vibe process disconnected")
        try:
            async for line in self.lines(self.process.stdout):
                message = json.loads(line)
                if "method" in message:
                    if "id" in message:
                        task = asyncio.create_task(self._answer(message))
                        self.tasks.add(task)
                        task.add_done_callback(self.tasks.discard)
                    else:
                        await self.notifications.put(message)
                elif message.get("id") in self.pending:
                    future = self.pending[message["id"]]
                    if not future.done():
                        if "error" in message:
                            future.set_exception(RuntimeError(json.dumps(message["error"])))
                        else:
                            future.set_result(message.get("result"))
        except Exception as exc:
            error = exc
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(error)
            await self.notifications.put({"method": "transport/disconnected"})

    async def _answer(self, message: dict[str, Any]) -> None:
        if message["method"] != "tools/call":
            await self.send({"jsonrpc": "2.0", "id": message["id"],
                             "error": {"code": -32601, "message": "Unsupported client callback"}})
            return
        try:
            result = await self.on_tool(message["params"])
            await self.send({"jsonrpc": "2.0", "id": message["id"], "result": result})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self.send({"jsonrpc": "2.0", "id": message["id"],
                             "error": {"code": -32000, "message": str(exc)}})

    async def close(self, *, kill: bool = False) -> None:
        if hasattr(self, "agent_server"):
            self.agent_server.close()
        # wait_closed waits for accepted connections on Python 3.12. Release
        # callbacks first: they may be waiting for receipts from this very run.
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if hasattr(self, "agent_server"):
            await self.agent_server.wait_closed()
        if not hasattr(self, "process"):
            if hasattr(self, "socket_root"):
                self.socket_root.cleanup()
            return
        if self.process.returncode is None:
            if kill:
                os.killpg(self.process.pid, signal.SIGKILL)
            else:
                self.process.stdin.close()
            try:
                await asyncio.wait_for(self.process.wait(), 10)
            except asyncio.TimeoutError:
                os.killpg(self.process.pid, signal.SIGTERM)
                await self.process.wait()
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(self.reader, self.stderr_reader, *tasks, return_exceptions=True)
        if hasattr(self, "socket_root"):
            self.socket_root.cleanup()
