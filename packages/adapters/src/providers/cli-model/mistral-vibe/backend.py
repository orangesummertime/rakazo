"""Durable private bridge; effects run exclusively in Rakazo, never in this service."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import pathlib
import signal
from typing import Any

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed
from native_rpc import NativeRpc


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def persist(path: pathlib.Path, value: Any) -> None:
    temporary = path.with_suffix('.pending')
    with temporary.open('w') as file:
        os.chmod(temporary, 0o600)
        json.dump(value, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)
    descriptor = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class Session:
    def __init__(self, root: pathlib.Path, executable: str, key: str):
        self.root = root / digest(key)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.root / 'bridge.json'
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {
            'version': 1, 'calls': {}, 'responses': {}, 'seen': [], 'usage': {}, 'text': {},
        }
        self.executable = executable
        self.lock = asyncio.Lock()
        self.rpc: NativeRpc | None = None
        self.futures: dict[str, asyncio.Future] = {}
        self.events: asyncio.Queue = asyncio.Queue()
        self.pump: asyncio.Task | None = None
        self.history_change_queued = False
        self.step_task: asyncio.Task | None = None
        self.control_lock = asyncio.Lock()
        self.suspending = False
        self.pending_projection: str | None = None

    def save(self) -> None:
        persist(self.path, self.state)

    def history_changed(self) -> None:
        # An update means "read the latest projection", not "read this old version".
        # Keep at most one pending read while snapshots and native generation overlap.
        if not self.history_change_queued:
            self.history_change_queued = True
            self.events.put_nowait({'type': 'changed'})

    @staticmethod
    async def deliver(send, value: dict) -> None:
        try:
            await send(value)
        except (ConnectionClosed, ConnectionError):
            # Losing a subscriber is not losing the computation. Persist its original
            # terminal response so the next identical step can collect it exactly once.
            pass

    async def tool(self, params: dict) -> dict:
        ident = params['callId']
        self.state['calls'][ident] = {**params, 'status': 'waiting'}
        self.save()  # Publish only after the stable id and original arguments are durable.
        future = asyncio.get_running_loop().create_future()
        self.futures[ident] = future
        await self.events.put({'type': 'tool', 'call': self.state['calls'][ident]})
        try:
            result = await future
            return {'output': result}
        finally:
            self.futures.pop(ident, None)

    @staticmethod
    def configuration(request: dict) -> str:
        return digest([request['model'], request['thinking'], request['contextWindow']])

    async def open(self, request: dict) -> bool:
        recovered = bool(self.state.get('session'))
        self.events = asyncio.Queue()
        self.history_change_queued = False
        home = self.root / 'home'
        vhome = home / '.vibe'
        work = self.root / 'work'
        vhome.mkdir(parents=True, exist_ok=True)
        work.mkdir(exist_ok=True)
        (vhome / 'config.toml').write_text(
            'active_model = "rakazo-model"\nenable_telemetry = false\n'
            # Recover an upstream stall inside the CLI, before the outer 180s
            # idle watchdog aborts its subscriber. This is not a generation cap.
            'api_timeout = 120.0\napi_stream_idle_timeout = 60.0\n'
            'api_retry_max_elapsed_time = 120.0\n[[models]]\n'
            'name = ' + json.dumps(request['model']) + '\nprovider = "mistral"\n'
            'alias = "rakazo-model"\nmax_context_length = ' + str(request['contextWindow']) +
            '\nauto_compact_threshold = ' + str(request['contextWindow']) +
            '\nsupports_images = true\nthinking = ' + json.dumps(request['thinking']) + '\n')
        env = dict(os.environ, HOME=str(home), VIBE_HOME=str(vhome))
        env.pop('MODEL_CLI_TRANSPORT_KEY', None)
        # Pre-upgrade journals already contain a plugin group named rakazo.
        # A distinct direct namespace avoids duplicating that persisted group,
        # without editing the journal or dropping any original tool/receipt.
        namespace = self.state.get('toolNamespace', 'rakazo_native' if recovered else 'rakazo')
        tools = [{'namespace': namespace, 'name': t['name'], 'description': t['description'],
                  'inputSchema': t['parameters'], 'outputSchema': None} for t in request['tools']]
        self.rpc = NativeRpc(self.executable, env, str(work), tools, self.tool)
        await self.rpc.start()
        config = {'cwd': str(work), 'systemPrompt': request['system'], 'headless': True,
                  'trustWorkspace': True, 'autoApprove': True, 'disabledTools': ['*']}
        if recovered:
            opened = await self.rpc.request('session/resume', {
                'sessionId': self.state['session'], 'interruptLeftTurn': True,
                'agentConfig': config,
            })
        else:
            opened = await self.rpc.request('session/start', {
                'agentConfig': config, 'model': 'rakazo-model', 'sessionOnly': True,
            })
            self.state['session'] = opened['state']['session']['id']
        configured = await self.rpc.request('config/model/write', {
            'sessionId': self.state['session'], 'modelAlias': 'rakazo-model',
            'reasoningEffort': request['thinking'], 'sessionOnly': True,
        })
        if configured.get('rejected'):
            raise RuntimeError('Official Vibe rejected the selected model reasoning settings')
        self.state['configuration'] = self.configuration(request)
        self.state['toolExposure'] = 'direct'
        self.state['toolNamespace'] = namespace
        self.resumed_state = opened['state']
        self.state['tools'] = digest(request['tools'])
        self.state['system'] = request['system']
        self.state['turn'] = None
        self.save()
        self.pump = asyncio.create_task(self.notifications())
        return recovered

    async def notifications(self) -> None:
        while True:
            event = await self.rpc.notifications.get()
            method = event['method']
            if method == 'turn/started':
                self.state['turn'] = event['params']['turn']['id']
                self.state['activeTurn'] = self.state['turn']
                self.save()
            elif method == 'turn/completed':
                await self.events.put({'type': 'completed', 'turn': event['params']['turn']})
            elif method == 'transport/disconnected':
                await self.events.put({'type': 'disconnected'})
                return
            elif method in ('history/entryAdded', 'history/entryUpdated'):
                self.history_changed()

    async def inject(self, blocks: list[dict]) -> None:
        if blocks and self.state.get('turn') and self.futures:
            await self.rpc.request('turn/steer', {
                'sessionId': self.state['session'], 'expectedTurnId': self.state['turn'],
                'message': blocks,
            })
            return
        if blocks:
            await self.rpc.request('session/context/inject', {
                'sessionId': self.state['session'], 'input': blocks, 'asMessage': False,
            })

    async def history(self) -> tuple[dict, list[dict]]:
        snapshot = await self.rpc.request('session/read', {
            'sessionId': self.state['session'],
            'history': {'limit': 500, 'direction': 'backward'},
        })
        entries = snapshot['state'].get('history', [])
        cursor = snapshot['state'].get('historyBeforeCursor')
        while cursor:
            page = await self.rpc.request('session/history/list', {
                'sessionId': self.state['session'],
                'page': {'cursor': cursor, 'limit': 500, 'direction': 'backward'},
            })
            entries = page['items'] + entries
            cursor = page.get('previousCursor')
        # Native history pages can overlap. An entry is not new model output
        # (or a new executor receipt) merely because another page contains it.
        return snapshot, list({entry['id']: entry for entry in entries}.values())

    def recovery_receipts(self, entries: list[dict]) -> list[dict]:
        settled = {entry['id'] for entry in entries if entry.get('type') == 'effect'
                   and entry.get('state', {}).get('status') == 'completed'}
        replayed = self.state.get('receiptReplays', {})
        return [{'id': ident, 'output': call['result']}
                for ident, call in self.state['calls'].items()
                if call['status'] == 'result'
                and 'effect-' + ident.removeprefix('client_tool:') not in settled
                and replayed.get(ident) != digest(call['result'])]

    async def snapshot(self, *, commit: bool = True) -> tuple[str, dict, str]:
        snapshot, entries = await self.history()
        text = []
        thinking = []
        reasoning = self.state.setdefault('reasoning', {})
        pending = []
        for entry in entries:
            if entry.get('type') in ('reasoning', 'message'):
                outcome = (entry.get('outcome') or {}).get('type')
                if outcome == 'discarded':
                    continue
                if entry.get('generationStatus', entry.get('generation_status')) == 'in_progress' and outcome != 'committed':
                    # Official upstream retries can discard and replace a partial
                    # generation. Pi's output is append-only: publish settled text,
                    # and signal genuine pending token activity separately.
                    pending.append(entry)
                    continue
            if entry.get('type') == 'reasoning':
                value = entry.get('text', '')
                before = reasoning.get(entry['id'], '')
                if not value.startswith(before):
                    raise RuntimeError('Native reasoning changed after delivery')
                thinking.append(value[len(before):])
                if commit:
                    reasoning[entry['id']] = value
                continue
            if entry.get('role') != 'assistant' or entry.get('type') != 'message':
                continue
            current = '\n'.join(p.get('text', '') for p in entry.get('content', []) if p['type'] == 'text')
            old = self.state['text'].get(entry['id'], '')
            if current.startswith(old):
                text.append(current[len(old):])
            elif current != old:
                raise RuntimeError('Native assistant history changed before delivered text')
            if commit:
                self.state['text'][entry['id']] = current
        usage = snapshot['state']['session'].get('tokenUsage', {})
        self.pending_projection = digest(pending) if pending else None
        return ''.join(text), usage, ''.join(thinking)

    async def step(self, request: dict, send) -> None:
        async with self.lock:
            self.step_task = asyncio.current_task()
            try:
                await self._step(request, send)
            except asyncio.CancelledError:
                await self.close()
                raise
            except Exception as exc:
                # Teardown belongs to the same critical section as the failed step.
                # A reconnect must never start against an RPC being closed by its predecessor.
                self.state['lastError'] = {'type': type(exc).__name__, 'message': str(exc)}
                self.save()
                await self.close()
                raise
            finally:
                self.step_task = None

    async def stop(self, *, cancelled: bool = False) -> None:
        async with self.control_lock:
            self.suspending = True
            try:
                if cancelled:
                    self.state['cancelled'] = True
                    self.save()
                # Do not wait indefinitely for a stalled inference to finish. Its
                # owner cleans up under the step lock; the durable ledger survives.
                if self.step_task and self.step_task is not asyncio.current_task():
                    self.step_task.cancel()
                async with self.lock:
                    await self.close()
            finally:
                self.suspending = False

    async def _step(self, request: dict, send) -> None:
        if self.state.get('cancelled'):
            raise RuntimeError('This native run was cancelled')
        if self.suspending:
            raise RuntimeError('Native run is suspending; resume the same durable model step')
        step_id = request['stepId']
        cached = self.state['responses'].get(step_id)
        if cached:
            await self.deliver(send, cached)
            return
        restart = (self.rpc is None or self.rpc.process.returncode is not None or
                   self.state.get('tools') != digest(request['tools']) or
                   self.state.get('configuration') != self.configuration(request))
        print(json.dumps({"bridgeStep": step_id, "restart": restart, "rpc": self.rpc is not None, "futures": len(self.futures), "changedTools": self.state.get("tools") != digest(request["tools"])}), flush=True)
        if restart and self.rpc:
            await self.close()
        previous_step = self.state.get('activeStep')
        previous_turn = self.state.get('activeTurn')
        recovered = await self.open(request) if restart else False
        for result in request['results']:
            call = self.state['calls'].get(result['id'])
            if call:
                if call.get('status') == 'result' and call['result'] != result['output']:
                    if result['id'] in self.futures and not self.futures[result['id']].done():
                        raise RuntimeError('Conflicting executor receipts for the same native call')
                    # Completed executor receipts are immutable authority. Full-history
                    # replay may render old tool results differently after a checkpoint;
                    # it must not replace an acknowledged receipt or fail a later call.
                    changes = self.state.setdefault('receiptViews', {})
                    changes[result['id']] = digest(result['output'])
                    continue
                call.update(status='result', result=result['output'])
        self.save()  # Results survive death before their RPC acknowledgement.
        pending = [c for c in self.state['calls'].values() if c['status'] == 'waiting']
        last_turn = (getattr(self, 'resumed_state', {}).get('turns') or [{}])[-1]
        if (recovered and previous_step == step_id and previous_turn and not pending and
                last_turn.get('id') == previous_turn and last_turn.get('status') == 'completed'):
            text, usage, thinking = await self.snapshot()
            await self.respond(step_id, {'type': 'complete', 'text': text,
                                         'usage': usage, 'thinking': thinking}, send)
            await self.close()
            return
        self.state['activeStep'] = step_id
        self.state['activeTurn'] = self.state.get('turn')
        self.save()
        if recovered and pending:
            text, usage, thinking = await self.snapshot()
            await self.respond(step_id, {'type': 'handoff', 'calls': pending, 'text': text,
                                         'usage': usage, 'thinking': thinking}, send)
            return
        delta = [m for m in request['messages'] if m['identity'] not in self.state['seen']]
        blocks = [block for message in delta for block in message['blocks']]
        if self.state['system'] != request['system']:
            await self.inject(request['systemUpdate'])
            self.state['system'] = request['system']
        if recovered:
            # session/resume already restores native history and the current
            # system prompt. Only receipts absent from that history need replay;
            # request.recovery contains the entire outer transcript's results.
            _, entries = await self.history()
            missing = self.recovery_receipts(entries)
            recovery = ([{'type': 'text', 'text':
                         'Actual executor receipts recovered after interruption. '
                         'These actions already ran; use their results without repeating them.\n'
                         + json.dumps(missing, ensure_ascii=False)}] if missing else [])
            await self.inject(recovery + blocks)
            self.state.setdefault('receiptReplays', {}).update(
                {result['id']: digest(result['output']) for result in missing})
            blocks = request['continue']
        elif self.futures:
            await self.inject(blocks)
            for ident, future in list(self.futures.items()):
                call = self.state['calls'][ident]
                if call['status'] == 'result' and not future.done():
                    future.set_result(call['result'])
            blocks = []
        self.state['seen'] = list(dict.fromkeys(self.state['seen'] + [m['identity'] for m in delta]))
        self.save()
        if blocks:
            started = await self.rpc.request('turn/start', {
                'sessionId': self.state['session'], 'message': blocks,
            })
            self.state['turn'] = started['turn']['id']
            self.state['activeTurn'] = self.state['turn']
            self.save()
        streamed = ''
        streamed_thinking = ''
        pending_projection = None
        while True:
            event = await self.events.get()
            if event['type'] == 'disconnected':
                raise RuntimeError('Official Vibe disconnected; retry the same durable model step')
            if event['type'] == 'changed':
                self.history_change_queued = False
                text, _usage, thinking = await self.snapshot(commit=False)
                if self.pending_projection and self.pending_projection != pending_projection:
                    pending_projection = self.pending_projection
                    await self.deliver(send, {'type': 'activity'})
                if thinking and thinking != streamed_thinking:
                    streamed_thinking = thinking
                    await self.deliver(send, {'type': 'thinking', 'thinking': thinking})
                if text and text != streamed:
                    streamed = text
                    await self.deliver(send, {'type': 'text', 'text': text})
                continue
            if event['type'] == 'completed' and event['turn']['id'] != self.state.get('turn'):
                continue  # A resume may publish the interrupted OLD turn's terminal event.
            text, usage, thinking = await self.snapshot()
            if event['type'] == 'tool':
                call = event['call']
                if call['status'] != 'waiting':
                    continue
                await self.respond(step_id, {'type': 'handoff', 'calls': [call],
                                             'text': text, 'usage': usage, 'thinking': thinking}, send)
                return
            if event['type'] == 'completed':
                turn = event['turn']
                self.state['turn'] = None
                if turn['status'] not in ('completed',):
                    raise RuntimeError('Official Vibe turn failed: ' + json.dumps(turn))
                await self.respond(step_id, {'type': 'complete', 'text': text,
                                             'usage': usage, 'thinking': thinking}, send)
                await self.close()
                return

    async def respond(self, step_id: str, response: dict, send) -> None:
        before = self.state['usage']
        totals = response['usage']
        response['usage'] = {key: max(0, value - before.get(key, 0)) for key, value in totals.items()
                             if isinstance(value, (int, float))}
        response['nativeSessionId'] = self.state['session']
        self.state['usage'] = totals
        self.state['responses'][step_id] = json.loads(json.dumps(response))
        self.state['activeStep'] = None
        self.state['activeTurn'] = None
        self.save()  # A lost websocket response is replayed, not regenerated.
        await self.deliver(send, response)

    async def close(self) -> None:
        if self.rpc:
            await self.rpc.close()
        if self.pump:
            self.pump.cancel()
            await asyncio.gather(self.pump, return_exceptions=True)
        self.rpc = None


async def main() -> None:
    root = pathlib.Path(os.environ['MODEL_CLI_STATE'])
    executable = os.environ['MODEL_CLI_EXECUTABLE']
    token = os.environ['MODEL_CLI_TRANSPORT_KEY']
    sessions: dict[str, Session] = {}

    async def connection(ws) -> None:
        async def send(value):
            await ws.send(json.dumps(value, ensure_ascii=False))
        try:
            value = json.loads(await ws.recv())
            if not hmac.compare_digest(value.pop('token', ''), token):
                await ws.close(1008, 'Authentication failed')
                return
            key = value['sessionKey']
            session = sessions.setdefault(key, Session(root, executable, key))
            if value['type'] == 'step':
                await session.step(value, send)
            elif value['type'] in ('suspend', 'cancel'):
                await session.stop(cancelled=value['type'] == 'cancel')
                await send({'type': 'accepted'})
            elif value['type'] == 'steer':
                if session.rpc and session.state.get('turn'):
                    params = {'sessionId': session.state['session'],
                              'expectedTurnId': session.state['turn'], 'message': value['blocks']}
                    await session.rpc.request('turn/steer', params)
                await send({'type': 'accepted'})
        except ConnectionClosed:
            return  # The durable response is retained for the next identical step.
        except Exception as exc:
            try:
                await send({'type': 'error', 'error': str(exc)})
            except (ConnectionClosed, ConnectionError):
                return

    stop = asyncio.get_running_loop().create_future()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, lambda: stop.done() or stop.set_result(None))
    async with serve(connection, os.environ.get('MODEL_CLI_HOST', '127.0.0.1'),
                     int(os.environ.get('MODEL_CLI_PORT', '3431')), max_size=None):
        try:
            await stop
        finally:
            await asyncio.gather(*(s.close() for s in sessions.values()))


if __name__ == '__main__':
    asyncio.run(main())
