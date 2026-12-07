"""Offline bridge recovery contract tests; no model, credentials or external effects."""
import asyncio
import json
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from backend import Session, digest


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def test_recovery_does_not_reinject_settled_native_receipts(self):
        session = Session(self.root, 'unused', 'settled-receipts')
        receipt = {'content': [{'type': 'text', 'text': 'ORIGINAL-' * 10000}]}
        session.state['calls'] = {
            'client_tool:one': {'status': 'result', 'result': receipt},
            'client_tool:two': {'status': 'result', 'result': {'exact': 'missing'}},
            'client_tool:waiting': {'status': 'waiting'},
        }
        effect = {'id': 'effect-one', 'type': 'effect', 'state': {'status': 'completed'}}
        self.assertEqual(session.recovery_receipts([effect, effect]),
                         [{'id': 'client_tool:two', 'output': {'exact': 'missing'}}])
        session.state['receiptReplays'] = {'client_tool:two': digest({'exact': 'missing'})}
        self.assertEqual(session.recovery_receipts([effect]), [])
        self.assertEqual(session.state['calls']['client_tool:one']['result'], receipt)

    def test_interrupted_native_effect_still_needs_original_executor_receipt(self):
        session = Session(self.root, 'unused', 'interrupted-receipt')
        receipt = {'content': [{'type': 'text', 'text': 'EXECUTED-ONCE'}], 'isError': False}
        session.state['calls']['client_tool:one'] = {'status': 'result', 'result': receipt}
        self.assertEqual(session.recovery_receipts([
            {'id': 'effect-one', 'type': 'effect', 'state': {'status': 'failed'}},
        ]), [{'id': 'client_tool:one', 'output': receipt}])

    async def test_overlapping_history_pages_publish_each_entry_once(self):
        session = Session(self.root, 'unused', 'overlapping-pages')
        session.state['session'] = 'native-session'
        def entry(ident, text):
            return {'id': ident, 'type': 'message', 'role': 'assistant',
                    'content': [{'type': 'text', 'text': text}]}
        early, late = entry('early', 'EARLY'), entry('late', 'LATE')
        async def request(method, params):
            if method == 'session/read':
                return {'state': {'history': [late], 'historyBeforeCursor': 'older',
                                  'session': {'tokenUsage': {}}}}
            return {'items': [early, late], 'previousCursor': None}
        session.rpc = SimpleNamespace(request=request)
        self.assertEqual((await session.snapshot(commit=False))[0], 'EARLYLATE')
        self.assertEqual((await session.snapshot())[0], 'EARLYLATE')
        self.assertEqual((await session.snapshot())[0], '')

    async def test_resume_injects_only_missing_receipts_and_new_messages(self):
        session = Session(self.root, 'unused', 'recovered-delta')
        settled = {'content': [{'type': 'text', 'text': 'ALREADY-NATIVE-' * 10000}]}
        missing = {'content': [{'type': 'text', 'text': 'ORIGINAL-MISSING-RECEIPT'}]}
        session.state.update(session='native-session', seen=['old-message'], calls={
            'client_tool:old': {'status': 'result', 'result': settled},
            'client_tool:missing': {'status': 'waiting'},
        })
        injected = []
        async def rpc_request(method, params):
            self.assertEqual(method, 'turn/start')
            await session.events.put({'type': 'completed', 'turn': {'id': 'NEW', 'status': 'completed'}})
            return {'turn': {'id': 'NEW'}}
        async def open_native(request):
            session.rpc = SimpleNamespace(request=rpc_request)
            session.state['system'] = request['system']
            return True
        async def history():
            return {}, [{'id': 'effect-old', 'type': 'effect', 'state': {'status': 'completed'}}]
        async def inject(blocks):
            injected.extend(blocks)
        async def snapshot():
            return 'RESUMED', {}, ''
        async def close():
            session.rpc = None
        session.open, session.history, session.inject = open_native, history, inject
        session.snapshot, session.close = snapshot, close
        block = lambda value: {'type': 'text', 'text': value}
        await session.step(dict(stepId='next', tools=[], model='test', thinking='high',
            contextWindow=1048576, system='CURRENT-SYSTEM',
            results=[{'id': 'client_tool:missing', 'output': missing}],
            messages=[{'identity': 'old-message', 'blocks': [block('OLD-ARCHIVE')]},
                      {'identity': 'new-message', 'blocks': [block('NEW-USER-MESSAGE')]}],
            systemUpdate=[block('DUPLICATED-SYSTEM')], recovery=[block('ALL-OLD-RECEIPTS')],
            **{'continue': [block('Continue')]}), self.sender([]))
        wire = json.dumps(injected)
        self.assertIn('ORIGINAL-MISSING-RECEIPT', wire)
        self.assertIn('NEW-USER-MESSAGE', wire)
        for forbidden in ('ALREADY-NATIVE', 'OLD-ARCHIVE', 'DUPLICATED-SYSTEM', 'ALL-OLD-RECEIPTS'):
            self.assertNotIn(forbidden, wire)
        self.assertEqual(Session(self.root, 'unused', 'recovered-delta').state['calls']
                         ['client_tool:missing']['result'], missing)

    async def test_retried_generation_discards_provisional_text_without_rewriting_subscriber(self):
        session = Session(self.root, 'unused', 'projection-retry')
        session.state['session'] = 'native-session'
        entry = dict(id='entry-1', type='message', role='assistant',
                     generationStatus='in_progress', content=[dict(type='text', text='FAILED-PARTIAL')])
        async def request(method, params):
            return {'state': {'session': {}, 'history': [entry]}}
        session.rpc = SimpleNamespace(request=request)
        text, _, _ = await session.snapshot(commit=False)
        self.assertEqual(text, '')
        self.assertIsNotNone(session.pending_projection)
        entry.update(generationStatus='completed', outcome={'type': 'discarded'})
        self.assertEqual((await session.snapshot())[0], '')
        entry.update(outcome={'type': 'committed'}, content=[dict(type='text', text='RECOVERED')])
        self.assertEqual((await session.snapshot())[0], 'RECOVERED')
        self.assertNotIn('FAILED-PARTIAL', json.dumps(session.state))

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = pathlib.Path(self.directory.name)

    def live_fixture(self, key):
        session = Session(self.root, 'unused', key)
        request = dict(stepId='step', tools=[], results=[], model='test', thinking='high',
                       contextWindow=1048576, system='rules', messages=[])
        session.state.update(session='native-session', system='rules', turn='native-turn',
                             configuration=Session.configuration(request), tools=digest([]))
        session.rpc = SimpleNamespace(process=SimpleNamespace(returncode=None))
        async def snapshot(*, commit=True):
            return 'original answer', {'outputTokens': 3}, 'original reasoning'
        async def close():
            session.rpc = None
        session.snapshot = snapshot
        session.close = close
        return session, request

    async def test_reset_subscriber_does_not_lose_terminal_result_or_regenerate_retry(self):
        session, request = self.live_fixture('reset-peer')
        session.history_changed()
        await session.events.put({'type': 'completed', 'turn': {'id': 'native-turn', 'status': 'completed'}})
        async def lost_peer(value):
            raise ConnectionResetError('test subscriber reset')
        await session.step(request, lost_peer)
        self.assertIsNone(session.rpc)
        replay = []
        restored = Session(self.root, 'unused', 'reset-peer')
        await restored.step({'stepId': request['stepId']}, self.sender(replay))
        self.assertEqual(replay[0]['type'], 'complete')
        self.assertEqual(replay[0]['text'], 'original answer')

    async def test_concurrent_same_step_reconnect_gets_persisted_result(self):
        session, request = self.live_fixture('concurrent-retry')
        started = asyncio.Event()
        original_snapshot = session.snapshot
        async def snapshot(*, commit=True):
            started.set()
            return await original_snapshot(commit=commit)
        session.snapshot = snapshot
        first = []
        retry = []
        one = asyncio.create_task(session.step(request, self.sender(first)))
        session.history_changed()
        await started.wait()
        two = asyncio.create_task(session.step(request, self.sender(retry)))
        await session.events.put({'type': 'completed', 'turn': {'id': 'native-turn', 'status': 'completed'}})
        await asyncio.gather(one, two)
        self.assertEqual(retry, [session.state['responses']['step']])
        self.assertEqual(retry[0]['text'], 'original answer')

    async def test_history_update_burst_coalesces_before_terminal_delivery(self):
        session, request = self.live_fixture('update-burst')
        reads = []
        original_snapshot = session.snapshot
        async def snapshot(*, commit=True):
            reads.append(commit)
            return await original_snapshot(commit=commit)
        session.snapshot = snapshot
        for _ in range(1000):
            session.history_changed()
        self.assertEqual(session.events.qsize(), 1)
        await session.events.put({'type': 'completed', 'turn': {'id': 'native-turn', 'status': 'completed'}})
        sent = []
        await session.step(request, self.sender(sent))
        self.assertEqual(reads, [False, True])
        self.assertEqual(sent[-1]['text'], 'original answer')

    async def test_historical_view_never_overwrites_acknowledged_executor_receipt(self):
        session, request = self.live_fixture('historical-view')
        original = {'content': [{'type': 'text', 'text': 'original receipt'}], 'isError': False}
        session.state['calls']['finished'] = {'status': 'result', 'result': original}
        request['results'] = [{'id': 'finished', 'output': {'content': [], 'isError': False}}]
        await session.events.put({'type': 'completed', 'turn': {'id': 'native-turn', 'status': 'completed'}})
        await session.step(request, self.sender([]))
        restored = Session(self.root, 'unused', 'historical-view')
        self.assertEqual(restored.state['calls']['finished']['result'], original)
        self.assertIn('finished', restored.state['receiptViews'])

    async def test_conflicting_live_unacknowledged_receipts_still_fail(self):
        session, request = self.live_fixture('real-conflict')
        original = {'content': [{'type': 'text', 'text': 'actual receipt'}]}
        session.state['calls']['live'] = {'status': 'result', 'result': original}
        session.futures['live'] = asyncio.get_running_loop().create_future()
        request['results'] = [{'id': 'live', 'output': {'content': []}}]
        with self.assertRaisesRegex(RuntimeError, 'Conflicting executor receipts'):
            await session.step(request, self.sender([]))
        self.assertEqual(session.state['calls']['live']['result'], original)
        self.assertIsNone(session.rpc)

    async def test_error_teardown_holds_the_step_lock_before_reconnect(self):
        session, request = self.live_fixture('teardown-order')
        closing = asyncio.Event()
        finish_close = asyncio.Event()
        async def close():
            self.assertTrue(session.lock.locked())
            closing.set()
            await finish_close.wait()
            session.rpc = None
        session.close = close
        session.state['cancelled'] = True
        task = asyncio.create_task(session.step(request, self.sender([])))
        await closing.wait()
        self.assertTrue(session.lock.locked())
        finish_close.set()
        with self.assertRaisesRegex(RuntimeError, 'cancelled'):
            await task

    async def test_suspend_stops_a_silent_step_without_waiting_for_inference(self):
        session, request = self.live_fixture('silent-suspend')
        started = asyncio.Event()
        original_step = session._step
        async def step(value, send):
            started.set()
            await original_step(value, send)
        session._step = step
        task = asyncio.create_task(session.step(request, self.sender([])))
        await started.wait()
        await session.stop()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(session.rpc)
        self.assertIsNone(session.step_task)
        self.assertFalse(session.suspending)
        self.assertFalse(session.state.get('cancelled', False))
        self.assertEqual(session.state['activeStep'], 'step')

    async def test_cancel_before_native_initialization_finishes_is_durable(self):
        session = Session(self.root, 'unused', 'cancel-opening')
        started = asyncio.Event()
        hold = asyncio.Event()
        async def open_native(value):
            started.set()
            await hold.wait()
        async def close():
            self.assertTrue(session.lock.locked())
        session.open = open_native
        session.close = close
        request = dict(stepId='step', tools=[], results=[], model='test', thinking='high', contextWindow=1048576)
        task = asyncio.create_task(session.step(request, self.sender([])))
        await started.wait()
        await session.stop(cancelled=True)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(Session(self.root, 'unused', 'cancel-opening').state['cancelled'])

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
