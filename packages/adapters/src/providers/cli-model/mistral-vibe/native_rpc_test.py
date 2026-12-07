"""Official agent-socket contract: direct tools and immutable callback identity."""
import asyncio
import json
import pathlib
import tempfile
import unittest
from native_rpc import NativeRpc


class AgentSocketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.calls = []
        async def execute(params):
            self.calls.append(params)
            return {'output': {'content': [{'type': 'text', 'text': 'ORIGINAL-RECEIPT'}]}}
        self.rpc = NativeRpc('unused', {}, self.directory.name, [
            {'namespace': 'rakazo', 'name': 'read', 'description': 'Original executor read',
             'inputSchema': {'type': 'object'}, 'outputSchema': None}], execute)
        self.path = pathlib.Path(self.directory.name) / 'agent.sock'
        self.server = await asyncio.start_unix_server(self.rpc.agent_connection, path=str(self.path))

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()
        await asyncio.gather(*self.rpc.tasks)
        self.directory.cleanup()

    async def request(self, method, params):
        reader, writer = await asyncio.open_unix_connection(str(self.path))
        writer.write((json.dumps({'jsonrpc': '2.0', 'id': 'request-17',
                                 'method': method, 'params': params}) + '\n').encode())
        await writer.drain()
        response = json.loads(await reader.readline())
        writer.close()
        await writer.wait_closed()
        self.assertEqual(response['id'], 'request-17')
        return response

    async def test_all_original_tools_are_direct_without_search_or_typescript(self):
        value = (await self.request('agent/initialize', {'protocolVersion': 2}))['result']
        self.assertEqual(value['protocolVersion'], 2)
        self.assertEqual(value['tools'], [dict(self.rpc.tools[0], name='rz_read', modelAccess='direct')])
        self.assertIsNone(value['workspace'])

    async def test_callback_id_and_large_original_arguments_round_trip_exactly(self):
        original = {'callbackId': 'client_tool:opaque-native-id', 'name': 'rakazo.rz_read',
                    'input': {'path': 'x' * 140000}}
        result = await self.request('tools/call', original)
        self.assertEqual(self.calls, [{'callId': original['callbackId'],
                                      'name': 'rakazo.read', 'input': original['input']}])
        self.assertEqual(result['result']['output']['content'][0]['text'], 'ORIGINAL-RECEIPT')

    async def test_failed_executor_returns_rpc_error_without_false_receipt(self):
        async def fail(params):
            raise RuntimeError('synthetic executor failure')
        self.rpc.on_tool = fail
        result = await self.request('tools/call', {'callbackId': 'native-1', 'name': 'rakazo.read', 'input': {}})
        self.assertEqual(result['error']['message'], 'synthetic executor failure')
        self.assertNotIn('result', result)

    async def test_migrated_namespace_preserves_original_executor_name_and_native_id(self):
        await self.request('tools/call', {'callbackId': 'client_tool:original-id',
                                        'name': 'rakazo_native.rz_read', 'input': {'path': 'old'}})
        self.assertEqual(self.calls, [{'callId': 'client_tool:original-id',
                                      'name': 'rakazo.read', 'input': {'path': 'old'}}])

    async def test_close_releases_accepted_connection_waiting_for_executor_receipt(self):
        waiting = asyncio.Event()
        blocked = asyncio.Event()
        async def execute(params):
            waiting.set()
            await blocked.wait()
        self.rpc.on_tool = execute
        self.rpc.agent_server = self.server
        reader, writer = await asyncio.open_unix_connection(str(self.path))
        try:
            writer.write((json.dumps({'jsonrpc': '2.0', 'id': 'pending', 'method': 'tools/call',
                         'params': {'callbackId': 'client_tool:one', 'name': 'rakazo.rz_read',
                                    'input': {}}}) + '\n').encode())
            await writer.drain()
            await waiting.wait()
            await asyncio.wait_for(self.rpc.close(), 1)
            self.assertEqual(await reader.read(), b'')
            self.assertFalse(self.rpc.tasks)
        finally:
            writer.close()
            await writer.wait_closed()
