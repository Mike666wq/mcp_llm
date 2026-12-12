"""Run on mint. Logs only timings and pass/fail, never credentials or arbitrary output."""
from pathlib import Path
import json
import sys
import time
import httpx

BASE = 'http://192.168.31.60:3425'
GROUP = 'group/locl-qwen4'


def verify(mode):
    caller = next(k for k in json.loads(Path('/opt/magpie/data/magpie/caller-keys.json').read_bytes())
                  if k['name'] == 'windows')
    headers = {'Authorization':'Bearer ' + caller['secret']}
    start = time.monotonic()
    with httpx.Client(trust_env=False, headers=headers, timeout=380) as client:
        if mode in ('chat','stream','tool'):
            payload = {'model': GROUP, 'messages':[{'role':'user','content':'只返回数字，38加59等于几？'}],
                       'chat_template_kwargs':{'enable_thinking':False},'stream':mode=='stream',
                       'temperature':0,'max_tokens':128}
            if mode=='tool':
                payload['messages'][0]['content']='Call get_weather for Hangzhou now.'
                payload['tools']=[{'type':'function','function':{'name':'get_weather','parameters':{
                    'type':'object','properties':{'city':{'type':'string'}},'required':['city']}}}]
            with client.stream('POST',BASE+'/v1/chat/completions',json=payload) as r:
                print(mode,'HTTP',r.status_code,r.headers.get('content-type'),flush=True)
                if r.status_code!=200:
                    raw=r.read().decode('utf8','replace')
                    print('flags',[s for s in ('401','403','404','400','502','timeout','unavailable','denied','invalid','unreachable','refused','no eligible','not found','rejected') if s in raw.lower()])
                    raise SystemExit(1)
                if mode=='stream':
                    first=None
                    done=False
                    out=''
                    for line in r.iter_lines():
                        if line=='data: [DONE]':
                            done=True
                            break
                        if line.startswith('data: '):
                            for x in json.loads(line[6:]).get('choices',[]):
                                v=x.get('delta',{}).get('content') or ''
                                out+=v
                                if v and first is None:
                                    first=round(time.monotonic()-start,2)
                    print('first token',first,'done',done)
                    assert done and out.strip()=='97'
                else:
                    msg=json.loads(r.read())['choices'][0]['message']
                    if mode=='tool':
                        f=msg['tool_calls'][0]['function']
                        assert f['name']=='get_weather' and json.loads(f['arguments'])['city']=='Hangzhou'
                    else:
                        assert msg['content'].strip()=='97'
        else:
            url=BASE+'/mcp/magpie/hub'
            client.headers['Accept']='application/json, text/event-stream'
            def rpc(method,params):
                r=client.post(url,json={'jsonrpc':'2.0','id':1,'method':method,'params':params})
                r.raise_for_status()
                if 'mcp-session-id' in r.headers:
                    client.headers['Mcp-Session-Id']=r.headers['mcp-session-id']
                if r.headers['content-type'].startswith('text/event-stream'):
                    d=next(json.loads(l[6:]) for l in r.text.splitlines() if l.startswith('data: ') and '"id"' in l)
                else:
                    d=r.json()
                assert 'error' not in d
                return d['result']
            rpc('initialize',{'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'golden-check','version':'1'}})
            client.post(url,json={'jsonrpc':'2.0','method':'notifications/initialized'})
            found=[t['name'] for t in rpc('tools/list',{})['tools'] if 'golden' in t['name'].lower() or t['name'].startswith('model_')]
            print('Golden tools',found,flush=True)
            if mode=='list':
                assert len(found)>=3
            else:
                suffix = 'model_chat' if mode == 'subchat' else 'model_' + mode
                name,=[n for n in found if n.endswith(suffix)]
                args={'prompt':'只返回数字，61加18是多少？','temperature':0,'max_tokens':64} if mode=='subchat' else {}
                result=rpc('tools/call',{'name':name,'arguments':args})
                assert not result.get('isError')
                data=result.get('structuredContent') or json.loads(result['content'][0]['text'])
                if args:
                    assert data['answer'].strip()=='79' and not data['truncated']
                else:
                    print('state',data['state'],'managed',data.get('managed'),'requests',data.get('requests'))
                    assert mode=='status' or data['loaded']
    print(mode,'PASS seconds',round(time.monotonic()-start,2))


if __name__=='__main__':
    for mode in sys.argv[1:]:
        verify(mode)
