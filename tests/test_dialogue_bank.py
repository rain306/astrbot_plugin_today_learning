import unittest, json, tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock,patch,Mock
import numpy as np
from astrbot_plugin_today_learning import dialogue_bank as lib

class Bank(unittest.IsolatedAsyncioTestCase):
 def test_filter(self):
  for t in ('晚上好呀','帮我处理下订单','我今天不舒服','请问明天怎么做','别笑我啦','123456789','如何把PDF转成图片'):
   self.assertFalse(lib.eligible(t), t)
  self.assertTrue(lib.eligible('拿过一次全勤奖也算杰出人才'))
 async def test_scope(self):
  with tempfile.TemporaryDirectory() as tmp:
   cfg={'qq_demo_enabled':True,'public_persona_id':'p','recall_gate_provider':'test'}
   f=Path(tmp)/'role-examples.npz'
   np.savez(f,scope=lib.scope(cfg),token='t',examples=json.dumps([dict(q="甲",a="乙",id=1,intent="自夸")]),vectors=np.eye(2))
   self.assertIsNone(lib.load(f,'wrong','t'))
   self.assertIsNone(lib.load(f,lib.scope(cfg),'wrong'))
   p=NS(config=cfg,context=None,weights=Mock(),catalog=NS(directory=tmp),recall=NS(model=AsyncMock(return_value=(None,'t')),query_vector=AsyncMock(return_value=[1,0])))
   with patch.object(lib,'generate',AsyncMock(side_effect=['0','1','1'])) as gate:
    a='这次晋级还得靠我打酱油'
    self.assertIsNone(await lib.select(p,'g',a))
    row=await lib.select(p,'g',a)
    self.assertTrue(lib.reserve(p,'g',row))
    self.assertFalse(lib.reserve(p,'g',row))
    self.assertIsNone(await lib.select(p,'g',a))
    self.assertTrue(await lib.select(p,'other',a))
    cfg['qq_demo_enabled']=False
    self.assertIsNone(await lib.select(p,'g',a))
    self.assertEqual(gate.await_count,3)
