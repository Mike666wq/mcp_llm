"""Smoke test the same stdio transport used by local agents and remote SSH clients."""
import argparse
import asyncio
from datetime import timedelta
import json
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def transport(destination=None):
    if destination:
        if destination.startswith('-') or any(c.isspace() for c in destination):
            raise ValueError('Use a single SSH host alias or user@host')
        return StdioServerParameters(command='ssh', args=[
            '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o',
            'ConnectTimeout=10', destination, r'D:\LLM\mcp_llm\mcp.cmd'])
    return StdioServerParameters(command=sys.executable,
                                 args=['-X', 'utf8', str(Path(__file__).resolve().with_name('ssh_stdio.py'))])


async def run(destination=None, chat=False, cycle=False):
    async with stdio_client(transport(destination)) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=45)) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            print('Tools:', ', '.join(sorted(tools)), flush=True)
            if not {'model_status', 'model_start', 'model_stop', 'model_restart',
                    'model_chat', 'model_configure'} <= tools:
                raise RuntimeError('Missing MCP tools')

            async def call(name, **kwargs):
                result = await session.call_tool(name, kwargs, read_timeout_seconds=timedelta(seconds=950))
                if result.isError:
                    raise RuntimeError(result.content[0].text)
                item = result.structuredContent
                if not item or item != json.loads(result.content[0].text):
                    raise RuntimeError('Missing or inconsistent MCP result')
                print(name, json.dumps(item, ensure_ascii=True), flush=True)
                return item

            state = await call('model_status')
            if cycle:
                if state['active'] or state['mcp_pending']:
                    raise RuntimeError('Busy')
                if (await call('model_stop'))['loaded']:
                    raise RuntimeError('Unload failed')
            if chat or cycle:
                answer = await call('model_chat', prompt='What is 37 + 48? Reply only with digits.',
                                    options={'temperature': 0.0, 'thinking': False, 'max_tokens': 64})
                if answer['answer'].strip() != '85' or answer['truncated']:
                    raise RuntimeError('Unexpected model result')
                if not (await call('model_status'))['loaded']:
                    raise RuntimeError('No loaded model')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--ssh', help='SSH host alias or user@host for the Windows model machine')
    parser.add_argument('--chat', action='store_true', help='Wake model and check inference')
    parser.add_argument('--cycle', action='store_true', help='Unload, then use model_chat to reload and infer')
    args = parser.parse_args()
    asyncio.run(run(args.ssh, args.chat, args.cycle))
