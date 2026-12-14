"""Offline bridge tests. No socket, policy file, model or manager process."""
import asyncio
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch, Mock, AsyncMock

import httpx

if __name__ == '__main__':
    sys.path.append(str(Path(__file__).resolve().parents[1]))
import win_bridge as bridge

ENV = {'USERNAME': 'testuser', 'SSH_CONNECTION': '192.168.31.60 55555 192.168.31.10 22',
       'SSH_ORIGINAL_COMMAND': 'golden-bridge-v1'}
POLICY = '{"user":"testuser","source":"192.168.31.60"}'
TOKEN = 'private-test-token-' * 3
READY = {'loaded': True, 'state': 'ready', 'model': 'Qwen4-35B-A3B'}
CHAT = '/v1/chat/completions'


def infer(body, path=CHAT):
    return {'op': 'infer', 'path': path, 'body': body}


class Output(io.BytesIO):
    def __init__(self):
        super().__init__()
        self.flushes = []

    def flush(self):
        self.flushes.append(self.tell())
        super().flush()


class Events(httpx.SyncByteStream):
    chunks = [b'data: "\xe4', b'\xb8\xad"\r\n\r\n', b'data: [DONE]\n\n']

    def __init__(self, broken=False):
        self.broken = broken

    def __iter__(self):
        yield from self.chunks
        if self.broken:
            raise RuntimeError(TOKEN)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENV))
        policy = self.enterContext(patch.object(bridge, 'POLICY'))
        self.policy = policy.read_text
        self.policy.return_value = POLICY
        self.token = self.enterContext(patch.object(bridge, 'manager_token', return_value=TOKEN))
        self.requests = []
        self.rpc = {'jsonrpc': '2.0', 'id': 1, 'result': {'structuredContent': READY}}
        self.response = httpx.Response(200, headers={'Content-Type': 'application/json; charset=utf-8'},
                                       content=b'{ "ok" : true }\n')
        real = httpx.Client
        self.client = self.enterContext(patch.object(httpx, 'Client', side_effect=lambda **kw:
            real(transport=httpx.MockTransport(self.handle), **kw)))

    def handle(self, request):
        self.requests.append(request)
        if request.url.port == 8765:
            return httpx.Response(200, json=self.rpc, headers={'Set-Cookie': 'secret=' + TOKEN})
        return self.response

    def call(self, request, status=200, mime='application/json'):
        raw = request if isinstance(request, bytes) else bridge.encode(request) + b'\n'
        self.out = Output()
        self.stdin = io.BytesIO(raw)
        bridge.run(self.stdin, self.out)
        wire = self.out.getvalue()
        self.assertNotIn(TOKEN.encode(), wire)
        head, body = wire.split(b'\n', 1)
        self.assertEqual(json.loads(head), {'status': status, 'type': mime})
        if status >= 400:
            self.assertTrue(json.loads(body)['error'])
            self.assertNotIn(b'private-prompt', body)
        return body

    def test_authorization_before_stdin_or_startup(self):
        for key, value in [('USERNAME', 'other'), ('SSH_CONNECTION', '192.168.31.600 1 host 22'),
                           ('SSH_CONNECTION', '192.168.31.60'), ('SSH_ORIGINAL_COMMAND', ''),
                           ('SSH_ORIGINAL_COMMAND', 'golden-bridge-v1 '),
                           ('SSH_ORIGINAL_COMMAND', 'golden-bridge-v1\nstatus')]:
            with patch.dict(os.environ, {key: value}):
                self.call(b'private-prompt', 403)
                self.assertEqual(self.stdin.tell(), 0)
        for policy in ('{}', 'null', '{', '{"user":"testuser"}', POLICY.replace('60', '61'),
                       POLICY.replace('testuser', 'other'), POLICY[:-1] + ',"user":"testuser"}'):
            self.policy.return_value = policy
            self.call({'op': 'start'}, 403)
        self.policy.side_effect = FileNotFoundError(TOKEN)
        self.call({'op': 'start'}, 403)
        self.token.assert_not_called()
        self.client.assert_not_called()

    def test_reject_before_manager(self):
        for request in (b'', b'\xff\n', b'{"op":"start","op":"status"}', [], {'op': 'stop'},
                        {'op': 'configure'}, {'op': 'shell'}, {'op': 'start', 'args': {}},
                        infer([]), infer({'stream': 'true'}), infer({}, CHAT + '?q=x'),
                        infer({}, 'http://127.0.0.1:8765/mcp'), infer({}, '/v1/engine/unload'),
                        infer({'messages': [{'content': [{'image_url': {'url': 'http://host'}}]}]}),
                        infer({'input': [{'type': 'input_file', 'file_id': 'file:///C:/secret'}]}),
                        infer({'messages': [{'content': [{'type': 'image', 'source': {'data': 'abc'}}]}]}),
                        infer({'audio_url': r'\\host\file'}), infer({'tools': [{'type': 'mcp'}]}),
                        infer({'response_format': {'schema': {'$ref': 'file:///secret'}}})):
            with self.subTest(request=request):
                self.call(request, 400)
        self.token.assert_not_called()
        self.client.assert_not_called()

    def test_byte_limit_and_one_line(self):
        size = 20 * 1024 * 1024
        raw = b'{"op":"status"}'.ljust(size - 1)
        self.call(raw + b' \n', 413)
        self.token.assert_not_called()
        self.call(raw + b'\nsecond\n')
        self.assertEqual(self.stdin.read(), b'second\n')
        self.token.assert_called_once()

    def test_control_results(self):
        for op in ('status', 'start'):
            if op == 'status':
                self.rpc['result'] = {'content': [{'type': 'text', 'text': '{"state":"offline"}'}]}
                expected = {'state': 'offline'}
            else:
                self.rpc['result'] = {'structuredContent': READY}
                expected = READY
            self.assertEqual(json.loads(self.call({'op': op})), expected)
            req = self.requests[-1]
            self.assertEqual(str(req.url), 'http://127.0.0.1:8765/mcp')
            self.assertEqual(req.headers['Authorization'], 'Bearer ' + TOKEN)
            self.assertEqual(json.loads(req.content)['params'], {'name': 'model_' + op, 'arguments': {}})
        self.assertEqual(len(self.requests), 2)

    def test_routes_body_and_token_isolation(self):
        for path in (CHAT, '/v1/messages', '/v1/completions', '/v1/responses'):
            body = {'model': 'other', 'messages': [{'role': 'user', 'content': '解释 https://example.org'}],
                    'temperature': 0.4, 'tools': [{'type': 'function', 'function': {'name': 'describe',
                    'parameters': {'type': 'object', 'properties': {'url': {'type': 'string'}}}}}]}
            self.assertEqual(self.call(infer(body, path)), b'{ "ok" : true }\n')
            rpc, req = self.requests[-2:]
            self.assertEqual(json.loads(rpc.content)['params']['name'], 'model_start')
            self.assertEqual(str(req.url), 'http://127.0.0.1:8090' + path)
            self.assertEqual(req.method, 'POST')
            self.assertEqual(json.loads(req.content), {**body, 'model': 'Qwen4-35B-A3B'})
            self.assertNotIn('authorization', req.headers)
            self.assertNotIn('cookie', req.headers)
        for call in self.client.call_args_list:
            self.assertIs(call.kwargs['trust_env'], False)
            self.assertIs(call.kwargs['follow_redirects'], False)

    def test_stream_flush_and_disconnect(self):
        for broken in (False, True):
            self.response = httpx.Response(200, headers={'content-type': 'text/event-stream; charset=utf-8'},
                                           stream=Events(broken))
            body = self.call(infer({'stream': True}), mime='text/event-stream')
            self.assertEqual(body, b''.join(Events.chunks))
            offsets = self.out.flushes
            self.assertEqual([b-a for a, b in zip(offsets, offsets[1:])], list(map(len, Events.chunks)))

    def test_chat_template_kwargs_exact_boolean_only(self):
        for invalid in (None, [], {}, {'enable_thinking': 0}, {'enable_thinking': 1},
                        {'enable_thinking': 'false'}, {'enable_thinking': None},
                        {'enable_thinking': True, 'other': False}, {'Enable_Thinking': True}):
            with self.subTest(invalid=invalid):
                self.call(infer({'chat_template_kwargs': invalid}), 400)
        self.call(infer({'chatTemplateKwargs': {'enable_thinking': True}}), 400)
        self.call(infer({'messages': [{'chat_template_kwargs': {'enable_thinking': False}}]}), 400)
        self.token.assert_not_called()
        for flag in (True, False):
            self.call(infer({'chat_template_kwargs': {'enable_thinking': flag}}))
            kwargs = json.loads(self.requests[-1].content)['chat_template_kwargs']
            self.assertEqual(set(kwargs), {'enable_thinking'})
            self.assertIs(kwargs['enable_thinking'], flag)

    def test_errors_are_private(self):
        req = infer({'prompt': 'private-prompt'})
        for code, expected in ((307, 502), (429, 429), (500, 500), (200, 502)):
            self.response = httpx.Response(code, headers={'location': 'http://external/'}, text=TOKEN + 'private-prompt')
            self.call(req, expected)
        self.assertEqual(len(self.requests), 8)
        self.token.side_effect = RuntimeError(TOKEN + 'private-prompt')
        self.call(req, 502)

    def test_no_inference_before_ready(self):
        for change in ({'state': 'loading'}, {'loaded': False}, {'model': 'other'}):
            self.rpc['result'] = {'structuredContent': {**READY, **change}}
            self.call(infer({}), 503)
        self.rpc['result'] = {'isError': True, 'content': [{'text': TOKEN}]}
        self.call(infer({}), 502)
        self.rpc['error'] = {'message': TOKEN}
        self.call(infer({}), 502)
        self.assertTrue(all(r.url.port == 8765 for r in self.requests))

    def test_real_stateless_mcp_in_memory(self):
        from mcp_server import create_app
        ctl = Mock(start=AsyncMock(return_value=READY), engine=Mock(close=AsyncMock()))
        app = create_app(ctl, TOKEN, ['127.0.0.1:8765'])

        async def post(url, **kwargs):
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False) as client:
                    return await client.post(url, **kwargs)

        client = Mock()
        client.post.side_effect = lambda *a, **kw: asyncio.run(post(*a, **kw))
        self.assertEqual(bridge.model_call(client, 'infer'), READY)
        ctl.start.assert_awaited_once_with()


@unittest.skipUnless(os.name == 'nt', 'Windows startup mutex')
class StartupTests(unittest.TestCase):
    def test_parallel_ssh_startup_is_serialized(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier, Lock
        import time
        import ssh_stdio

        gate = Barrier(2, timeout=5)
        active = Lock()

        def ensure():
            self.assertTrue(active.acquire(blocking=False))
            try:
                time.sleep(0.05)
                return TOKEN
            finally:
                active.release()

        def request():
            gate.wait()
            return bridge.manager_token()

        with patch.object(ssh_stdio, 'ensure_manager', side_effect=ensure):
            with ThreadPoolExecutor(max_workers=2) as pool:
                calls = [pool.submit(request) for _ in range(2)]
                for call in calls:
                    self.assertEqual(call.result(), TOKEN)


if __name__ == '__main__':
    unittest.main()


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENV))
        policy = self.enterContext(patch.object(bridge, 'POLICY'))
        policy.read_text.return_value = POLICY
        self.token = self.enterContext(patch.object(bridge, 'manager_token', return_value=TOKEN))
        self.requests = []
        self.rpc = {'jsonrpc': '2.0', 'id': 1, 'result': {'structuredContent': {'state': 'ready'}}}
        real = httpx.Client
        self.enterContext(patch.object(httpx, 'Client', side_effect=lambda **kw:
                          real(transport=httpx.MockTransport(self.handle), **kw)))

    def handle(self, request):
        self.requests.append(request)
        return httpx.Response(200, json=self.rpc)

    def call(self, request, status=200):
        out = Output()
        bridge.run(io.BytesIO(bridge.encode(request) + bytes([10])), out)
        head, body = out.getvalue().split(bytes([10]), 1)
        self.assertEqual(json.loads(head)['status'], status, body[:200])
        return body

    def test_control_arguments_are_forwarded(self):
        for op, request, tool, expected in (
                ('models', {'op': 'models'}, 'models_status', {}),
                ('stop', {'op': 'stop', 'model': 'asr'}, 'model_stop', {'model': 'asr'}),
                ('restart', {'op': 'restart', 'model': 'embedding'}, 'model_restart',
                 {'model': 'embedding'}),
                ('configure', {'op': 'configure', 'model': 'asr', 'idle_seconds': 180},
                 'model_configure', {'model': 'asr', 'idle_seconds': 180}),
                ('configure', {'op': 'configure', 'model': 'golden', 'reset': True,
                               'options': {'temperature': 0.2, 'thinking': True}},
                 'model_configure', {'model': 'golden', 'reset': True,
                                     'options': {'temperature': 0.2, 'thinking': True}})):
            with self.subTest(op=op):
                self.requests.clear()
                self.call(request)
                params = json.loads(self.requests[-1].content)['params']
                self.assertEqual(params['name'], tool)
                self.assertEqual(params['arguments'], expected)

    def test_control_rejects_bad_arguments(self):
        for request in ({'op': 'models', 'model': 'asr'}, {'op': 'models', 'x': 1},
                        {'op': 'stop'}, {'op': 'stop', 'model': 'other'},
                        {'op': 'stop', 'model': 'asr', 'x': 1},
                        {'op': 'restart', 'model': None},
                        {'op': 'configure'}, {'op': 'configure', 'model': 'asr'},
                        {'op': 'configure', 'model': 'asr', 'idle_seconds': 5},
                        {'op': 'configure', 'model': 'asr', 'idle_seconds': True},
                        {'op': 'configure', 'model': 'asr', 'idle_seconds': None},
                        {'op': 'configure', 'model': 'asr', 'options': {}},
                        {'op': 'configure', 'model': 'asr', 'options': {'temperature': 9}},
                        {'op': 'configure', 'model': 'asr', 'options': {'thinking': 1}},
                        {'op': 'configure', 'model': 'asr', 'options': {'evil': 1}},
                        {'op': 'configure', 'model': 'asr', 'reset': 'yes'}):
            with self.subTest(request=request):
                self.call(request, 400)
        self.token.assert_not_called()
