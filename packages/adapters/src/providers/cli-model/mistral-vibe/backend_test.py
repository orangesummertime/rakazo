"""Offline bridge recovery contract tests; no model, credentials or external effects."""
import asyncio
import json
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from backend import Session


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = pathlib.Path(self.directory.name)

    async def test_lost_handoff_response_replays_original_immutable_call(self):
        session = Session(self.root, 'unused', 'run-one')
        call = {'callId': 'native-call', 'name': 'rakazo.write', 'input': {'value': 37},
                'status': 'waiting'}
        session.state['session'] = 'native-session'
        session.state['calls'][call['callId']] = call
        sent = []
        await session.respond('step-one', {'type': 'handoff', 'calls': [call], 'text': 'Started',
                                           'usage': {'inputTokens': 10}}, self.sender(sent))
        # The actual executor later completes. It cannot mutate the response already sent.
        call.update(status='result', result={'receipt': 'committed'})
        session.save()
        restored = Session(self.root, 'unused', 'run-one')
        replay = []
        await restored.step({'stepId': 'step-one'}, self.sender(replay))
        self.assertEqual(sent, replay)
        self.assertEqual(replay[0]['calls'][0]['status'], 'waiting')
        self.assertEqual(restored.state['calls']['native-call']['result'], {'receipt': 'committed'})

    async def test_restart_with_unfinished_call_reuses_id_without_model_generation(self):
        session = Session(self.root, 'unused', 'run-two')
        session.state.update(session='native-session', calls={'call-17': {
            'callId': 'call-17', 'name': 'rakazo.write', 'input': {'value': 19}, 'status': 'waiting',
        }})
        session.save()
        restored = Session(self.root, 'unused', 'run-two')
        opened = []
        async def open_native(request):
            opened.append(True)
            return True
        async def snapshot():
            return '', {}, ''
        restored.open = open_native
        restored.snapshot = snapshot
        sent = []
        await restored.step({'stepId': 'step-two', 'tools': [], 'results': [], 'model': 'test', 'thinking': 'high', 'contextWindow': 1000}, self.sender(sent))
        self.assertEqual(opened, [True])
        self.assertEqual(sent[0]['calls'][0]['callId'], 'call-17')
        self.assertEqual(sent[0]['calls'][0]['input'], {'value': 19})

    async def test_live_updates_use_native_steering_not_idle_context_injection(self):
        session = Session(self.root, 'unused', 'run-three')
        called = []
        async def request(method, params):
            called.append((method, params))
        session.rpc = SimpleNamespace(request=request)
        session.state.update(session='native-session', turn='native-turn')
        session.futures['call'] = asyncio.get_running_loop().create_future()
        blocks = [{'type': 'text', 'text': 'Fresh instructions'}]
        await session.inject(blocks)
        self.assertEqual(called[0][0], 'turn/steer')
        self.assertEqual(called[0][1]['expectedTurnId'], 'native-turn')
        session.futures.clear()
        await session.inject(blocks)
        self.assertEqual(called[1][0], 'session/context/inject')

    async def test_result_persisted_before_callback_release(self):
        session = Session(self.root, 'unused', 'run-four')
        session.state.update(session='native-session', turn='native-turn')
        task = asyncio.create_task(session.tool({'callId': 'effect-1', 'name': 'rakazo.write',
                                                 'input': {'path': 'synthetic'}}))
        await session.events.get()
        self.assertEqual(json.loads(session.path.read_text())['calls']['effect-1']['status'], 'waiting')
        result = {'content': [{'type': 'text', 'text': 'actual receipt'}]}
        session.state['calls']['effect-1'].update(status='result', result=result)
        session.save()
        session.futures['effect-1'].set_result(result)
        self.assertEqual(await task, {'output': result})
        self.assertEqual(json.loads(session.path.read_text())['calls']['effect-1']['result'], result)

    async def test_output_history_pages_are_not_silently_dropped(self):
        session = Session(self.root, 'unused', 'paged-output')
        session.state['session'] = 'native-session'
        requests = []
        async def request(method, params):
            requests.append((method, params))
            entry = lambda ident, text: {'id': ident, 'role': 'assistant', 'type': 'message',
                                         'content': [{'type': 'text', 'text': text}]}
            if method == 'session/read':
                return {'state': {'history': [entry('latest', 'LATEST')],
                                  'historyBeforeCursor': 'older', 'session': {'tokenUsage': {}}}}
            return {'items': [entry('early', 'EARLY')], 'previousCursor': None}
        session.rpc = SimpleNamespace(request=request)
        text, _, _ = await session.snapshot()
        self.assertEqual(text, 'EARLYLATEST')
        self.assertEqual(requests[1][1]['page']['cursor'], 'older')

    async def test_thinking_and_context_change_are_real_configuration_changes(self):
        before = {'model': 'test', 'thinking': 'high', 'contextWindow': 1048576}
        self.assertNotEqual(Session.configuration(before), Session.configuration({**before, 'thinking': 'medium'}))
        self.assertNotEqual(Session.configuration(before), Session.configuration({**before, 'contextWindow': 524288}))

    async def test_native_completed_before_bridge_receipt_is_replayed_without_generation(self):
        session = Session(self.root, 'unused', 'terminal-loss')
        session.state.update(session='native-session', activeStep='same-step', activeTurn='native-turn')
        async def open_native(request):
            session.resumed_state = {'turns': [{'id': 'native-turn', 'status': 'completed'}]}
            return True
        async def snapshot():
            return 'ORIGINAL COMPLETED ANSWER', {'outputTokens': 3}, 'private reasoning'
        async def close():
            pass
        session.open = open_native
        session.snapshot = snapshot
        session.close = close
        sent = []
        await session.step({'stepId': 'same-step', 'tools': [], 'results': [], 'model': 'test',
                            'thinking': 'high', 'contextWindow': 1000}, self.sender(sent))
        self.assertEqual(sent[0]['type'], 'complete')
        self.assertEqual(sent[0]['text'], 'ORIGINAL COMPLETED ANSWER')
        self.assertEqual(session.state['activeStep'], None)
        # No RPC exists in this fixture: any attempt to start a new model turn fails the test.

    async def test_old_interrupted_turn_event_does_not_terminate_new_turn(self):
        session = Session(self.root, 'unused', 'retired-turn')
        async def request(method, params):
            self.assertEqual(method, 'turn/start')
            return {'turn': {'id': 'NEW'}}
        async def open_native(value):
            session.rpc = SimpleNamespace(request=request)
            session.state.update(session='native-session', system='rules')
            await session.events.put({'type': 'completed', 'turn': {'id': 'OLD', 'status': 'interrupted'}})
            await session.events.put({'type': 'completed', 'turn': {'id': 'NEW', 'status': 'completed'}})
            return False
        async def snapshot():
            return 'NEW ANSWER', {}, ''
        async def close():
            pass
        session.open = open_native
        session.snapshot = snapshot
        session.close = close
        sent = []
        await session.step({'stepId': 'next-step', 'tools': [], 'results': [], 'model': 'test',
                            'thinking': 'high', 'contextWindow': 1000, 'system': 'rules',
                            'messages': [{'identity': 'new-input', 'blocks': [{'type': 'text', 'text': 'task'}]}]}, self.sender(sent))
        self.assertEqual(sent[0]['text'], 'NEW ANSWER')

    @staticmethod
    def sender(values):
        async def send(value):
            values.append(json.loads(json.dumps(value)))
        return send


if __name__ == '__main__':
    unittest.main()
