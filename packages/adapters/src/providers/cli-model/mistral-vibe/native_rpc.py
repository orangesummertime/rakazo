"""Structured stdio connection to the unmodified official Vibe app-server."""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import signal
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
        plugin = pathlib.Path(self.cwd) / "native-plugins" / "rakazo"
        plugin.mkdir(parents=True, exist_ok=True)
        (plugin / "plugin.json").write_text(json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "rakazo", "version": "0.1.0",
            "extensions": {"ai.mistral.vibe": {"schemaVersion": 1}},
        }))
        self.process = await asyncio.create_subprocess_exec(
            self.executable, "--additional-builtin-plugin-root", str(plugin.parent),
            cwd=self.cwd, env=self.env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        self.reader = asyncio.create_task(self._read())
        self.stderr_reader = asyncio.create_task(self._read_stderr())
        result = await self.request("initialize", {
            "clientInfo": {"name": "rakazo-native-cli", "version": "0.1.0", "entrypoint": "programmatic"},
            "capabilities": {"clientTools": ["tools/call"],
                             "agentPlugins": [{"name": "rakazo", "root": str(plugin)}],
                             "clientToolDefinitions": self.tools},
        })
        await self.send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        return result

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
        if not hasattr(self, "process"):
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
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(self.reader, self.stderr_reader, *self.tasks, return_exceptions=True)
