import asyncio
import tempfile
import unittest
from pathlib import Path
from app.adapters import build_adapter, CliMcpAdapter
from app.schemas import EndpointConfigModel

SERVER = r"""
import json,sys,time
sys.stdin.reconfigure(encoding="utf8")
def emit(**obj):
    print(json.dumps(dict(jsonrpc="2.0",**obj)),flush=True)
for line in sys.stdin:
    msg=json.loads(line)
    if 'method' not in msg:
        assert msg['result']['outcome']['outcome']=='cancelled'
        emit(id=3,result={'stopReason':'end_turn'})
        continue
    name=msg['method']
    if name=='session/cancel':
        open('cancelled','w').close()
        break
    seq=msg['id']
    if name=='initialize': emit(id=seq,result={'protocolVersion':1})
    elif name=='session/new': emit(id=seq,result={'sessionId':'mine'})
    elif name=='session/prompt':
        text=msg['params']['prompt'][0]['text']
        def chunk(session,kind,value):
            emit(method='session/update',params=dict(sessionId=session,update=dict(sessionUpdate=kind,content=dict(type='text',text=value))))
        chunk('other','agent_message_chunk','WRONG')
        chunk('mine','agent_thought_chunk','PRIVATE')
        chunk('mine','agent_message_chunk','out:')
        chunk('mine','agent_message_chunk',text)
        if text=='deny': emit(id=22,method='session/request_permission',params={})
        elif text=='quota': emit(id=seq,error=dict(code=429,message='quota'))
        elif text=='timeout': continue
        else: emit(id=seq,result={'stopReason':'max_tokens' if text=='short' else 'end_turn'})
"""
class Transport(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root=Path(d.name)
        path=self.root/'fake.py'
        path.write_text(SERVER,encoding='utf8')
        cfg=EndpointConfigModel(command_path=str(path),cli_transport='acp').model_dump()
        cfg['working_dir']=str(self.root)
        self.agent=build_adapter('cli_mcp',cfg)
    async def test_existing(self):
        self.assertIs(type(build_adapter('cli_mcp',{})),CliMcpAdapter)
    async def test_parallel(self):
        self.assertTrue((await self.agent.test_connection()).ok)
        results=await asyncio.gather(*(self.agent.execute('岗位',x) for x in ['甲','乙']))
        self.assertEqual([r.output for r in results],['out:岗位\n\n甲','out:岗位\n\n乙'])
    async def test_reject_partial(self):
        for prompt in ['deny','quota','short']:
            r=await self.agent.execute('',prompt)
            self.assertFalse(r.ok)
            self.assertEqual(r.output,'')
            self.assertEqual(r.is_rate_limit,prompt=='quota')
    async def test_timeout(self):
        self.agent.timeout_sec=1.5
        self.assertTrue((await self.agent.execute('','timeout')).is_timeout)
        self.assertTrue((self.root/'cancelled').exists())

