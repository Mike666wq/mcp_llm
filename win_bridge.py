"""One authorized SSH request per process. No SSH input is a command line."""
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
POLICY = ROOT / '.runtime' / 'bridge-policy.json'
LIMIT = 20 * 1024 * 1024
MODEL = 'Qwen4-35B-A3B'
PATHS = {'/v1/chat/completions', '/v1/responses', '/v1/messages', '/v1/completions'}
MODELS = ('golden', 'asr', 'embedding', 'rerank')
TOOLS = {'status': 'model_status', 'models': 'models_status', 'start': 'model_start',
         'stop': 'model_stop', 'restart': 'model_restart', 'configure': 'model_configure'}
SAMPLING = {'temperature': (0, 2), 'top_p': (0, 1), 'top_k': (0, 512),
            'max_tokens': (1, 16384), 'thinking': None}
JSON = 'application/json'
SSE = 'text/event-stream'


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def authorized():
    env = os.environ
    if env.get('SSH_ORIGINAL_COMMAND') != 'golden-bridge-v1':
        return False
    try:
        source, client_port, server, server_port = env.get('SSH_CONNECTION', '').split()
        policy = json.loads(POLICY.read_text(encoding='utf-8-sig'), object_pairs_hook=unique_object)
        return (isinstance(policy, dict) and set(policy) == {'user', 'source'}
                and bool(policy['user']) and env.get('USERNAME') == policy['user']
                and source == policy['source']
                and all(p.isascii() and p.isdecimal() and 0 < int(p) <= 65535
                        for p in (client_port, server_port)))
    except (OSError, ValueError, RecursionError):
        return False


# Only text content blocks. Plain prompt text may discuss URLs and file paths.
# Never pass resource-bearing blocks, hosted tools or template overrides to Golden.
BLOCKED = {'url', 'uri', 'path', 'source', 'file', 'filename', 'image', 'audio', 'video',
           'media', 'multimodal', 'attachments', 'documents', 'images', 'videos', 'files',
           'modalities', 'chattemplate', 'mmprocessorkwargs', 'lora', 'adapters', 'data',
           'inputimage', 'inputaudio', 'inputvideo', 'inputfile', 'filedata', 'multimodaldata',
           'chattemplatekwargs', 'mediadata', 'imagedata', 'audiodata', 'videodata'}


def check_text(value, depth=0, schema=False):
    if depth > 64:
        raise ValueError
    if isinstance(value, list):
        for item in value:
            check_text(item, depth + 1, schema)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in ('$ref', '$dynamicRef', '$recursiveRef') and not (isinstance(item, str) and item.startswith('#')):
                raise ValueError
            name = key.casefold().replace('_', '').replace('-', '')
            if schema and name != 'chattemplatekwargs':
                check_text(item, depth + 1, True)
                continue
            if depth == 0 and key == 'chat_template_kwargs':
                if (not isinstance(item, dict) or set(item) != {'enable_thinking'}
                        or type(item['enable_thinking']) is not bool):
                    raise ValueError
                continue
            if name in BLOCKED or name.endswith(('url', 'uri', 'path', 'fileid')):
                raise ValueError
            if name == 'type' and item not in ('text', 'input_text', 'output_text', 'message',
                                               'function', 'function_call', 'function_call_output',
                                               'tool_use', 'tool_result', 'thinking', 'reasoning',
                                               'json_object', 'json_schema', 'object', 'array', 'string',
                                               'number', 'integer', 'boolean', 'null', 'auto', 'any',
                                               'tool', 'none', 'enabled', 'disabled', 'ephemeral'):
                raise ValueError
            # Property names in tool and output schemas describe generated text.
            check_text(item, depth + 1, key in ('parameters', 'input_schema', 'schema'))


def valid_option(name, value):
    if name == 'thinking':
        return type(value) is bool
    if type(value) is bool or type(value) not in (int, float):
        return False
    low, high = SAMPLING[name]
    return low <= value <= high


def check_control(op, request):
    """Validate remote model control. Only fixed keys, types and ranges reach the manager."""
    shape = {'models': {'op'}, 'status': {'op', 'model'}, 'start': {'op', 'model'},
             'stop': {'op', 'model'}, 'restart': {'op', 'model'},
             'configure': {'op', 'model', 'idle_seconds', 'reset', 'options'}}[op]
    if not set(request) <= shape:
        raise ValueError
    arguments = {}
    if op != 'models':
        model = request.get('model')
        if model not in MODELS:
            raise ValueError
        arguments['model'] = model
    if op == 'configure':
        if 'idle_seconds' in request:
            idle = request['idle_seconds']
            if type(idle) is not int or not (idle == 0 or 30 <= idle <= 86400):
                raise ValueError
            arguments['idle_seconds'] = idle
        reset = request.get('reset', False)
        if type(reset) is not bool:
            raise ValueError
        if reset:
            arguments['reset'] = True
        options = request.get('options')
        if options is not None:
            if (not isinstance(options, dict) or not options
                    or not set(options) <= set(SAMPLING)
                    or not all(valid_option(k, v) for k, v in options.items())):
                raise ValueError
            arguments['options'] = options
        if not {'idle_seconds', 'reset', 'options'} & set(request):
            raise ValueError
    return arguments


def read_request(stream):
    line = stream.readline(LIMIT + 1)
    if len(line) > LIMIT:
        raise OverflowError
    request = json.loads(line.decode('utf-8'), object_pairs_hook=unique_object)
    if not isinstance(request, dict):
        raise ValueError
    op = request.get('op')
    if op in ('status', 'start') and len(request) == 1:
        return op, None, None
    if op in ('models', 'status', 'start', 'stop', 'restart', 'configure'):
        arguments = check_control(op, request)
        return op, arguments, None
    if op != 'infer' or set(request) != {'op', 'path', 'body'} or request['path'] not in PATHS:
        raise ValueError
    body = request['body']
    if not isinstance(body, dict) or not isinstance(body.get('stream', False), bool):
        raise ValueError
    body['model'] = MODEL
    check_text(body)
    return op, request['path'], encode(body)


def manager_token():
    # -I excludes the script directory. Only add the trusted absolute project path.
    if str(ROOT) not in sys.path:
        sys.path.append(str(ROOT))
    from ssh_stdio import ensure_manager
    if os.name != 'nt':
        return ensure_manager()

    # Serialize cold starts across SSH processes without creating a lock file.
    # Release before MCP calls or generation. Controller.start owns the model lock.
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32')
    create = kernel.CreateMutexW
    create.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    create.restype = wintypes.HANDLE
    wait = kernel.WaitForSingleObject
    wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    wait.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = create(None, False, r'Global\GoldenMcpBridgeStartupV1')
    if not handle:
        raise RuntimeError
    try:
        if wait(handle, 45000) not in (0, 0x80):  # acquired or abandoned
            raise RuntimeError
        try:
            return ensure_manager()
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


def model_call(client, op, arguments=None):
    token = manager_token()
    if not token or not token.isascii() or not token.isprintable() or ' ' in token:
        raise RuntimeError
    if op == 'infer':
        tool, params = 'model_start', {'bridge_pid': os.getpid()}
    else:
        tool, params = TOOLS[op], dict(arguments or {})
    # FastMCP here is stateless_http=True, json_response=True. Never install
    # Authorization on the client or forward MCP response headers/cookies.
    response = client.post('http://127.0.0.1:8765/mcp', headers={
        'Authorization': 'Bearer ' + token, 'Accept': JSON + ', ' + SSE,
        'MCP-Protocol-Version': '2025-06-18',
    }, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
             'params': {'name': tool, 'arguments': params}})
    response.raise_for_status()
    rpc = response.json()
    if rpc.get('jsonrpc') != '2.0' or rpc.get('id') != 1 or 'error' in rpc:
        raise RuntimeError
    result = rpc['result']
    if result.get('isError'):
        raise RuntimeError
    data = result.get('structuredContent')
    if data is None:
        data = json.loads(result['content'][0]['text'])
    if not isinstance(data, dict) or token in json.dumps(data, ensure_ascii=False):
        raise RuntimeError
    return data


def header(out, status, mime):
    out.write(encode({'status': status, 'type': mime}) + b'\n')
    out.flush()


def reply(out, status, payload):
    header(out, status, JSON)
    out.write(payload)
    out.flush()


def error(out, status, message):
    reply(out, status, encode({'error': message}))


def run(stdin, stdout):
    if not authorized():
        return error(stdout, 403, 'Forbidden')
    try:
        op, detail, body = read_request(stdin)
    except OverflowError:
        return error(stdout, 413, 'Request too large')
    except (ValueError, TypeError, RecursionError, OSError):
        return error(stdout, 400, 'Invalid request')

    committed = False
    try:
        import httpx
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=960) as client:
            data = model_call(client, op, detail)
        if op != 'infer':
            payload = encode(data)
            committed = True
            return reply(stdout, 200, payload)
        if data.get('loaded') is not True or data.get('state') != 'ready' or data.get('model') != MODEL:
            return error(stdout, 503, 'Model unavailable')
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=960) as client:
            with client.stream('POST', 'http://127.0.0.1:8090' + detail, content=body,
                               headers={'Content-Type': JSON, 'Accept-Encoding': 'identity'}) as response:
                status = response.status_code
                if not 200 <= status < 300:
                    committed = True
                    return error(stdout, status if 400 <= status < 600 else 502, 'Inference failed')
                mime = response.headers.get('content-type', '').partition(';')[0].strip().lower()
                if mime not in (JSON, SSE):
                    raise RuntimeError
                if mime == JSON:
                    payload = response.read()
                    committed = True
                    return reply(stdout, status, payload)
                committed = True
                header(stdout, status, mime)
                for chunk in response.iter_bytes():
                    stdout.write(chunk)
                    stdout.flush()
    except Exception:
        # Once streaming has started only EOF is legal, never a second frame.
        if not committed:
            error(stdout, 502, 'Upstream failure')


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    try:
        # Also silence inherited stderr from ensure_manager's startup helper.
        with open(os.devnull, 'wb') as sink:
            os.dup2(sink.fileno(), 2)
        run(sys.stdin.buffer, sys.stdout.buffer)
    except Exception:
        sys.exit(1)
