from types import SimpleNamespace as N
from unittest.mock import AsyncMock,Mock,patch
import unittest
from astrbot_plugin_today_learning import tone,main,learning_config,dialogue_bank,partners
from astrbot.api.message_components import Plain

class Tone(unittest.IsolatedAsyncioTestCase):
 def test_cases(self):
  for msg in ("晚安呀","你好","中午好！","先睡了，晚安","谢谢你啦","在吗？","早安大家","知道了，谢谢","好嘞，辛苦了","行，回头见"):
   self.assertEqual(tone.quiet_reason(msg),"greeting",msg)
  for msg in ("我是真的很难受","先别损我，听我说","能不拿这个开玩笑吗","不要再挖苦我了","刚刚失业了","我暂时不想玩梗","请别猜对方的身份"):
   self.assertEqual(tone.quiet_reason(msg),"care",msg)
  for msg in ("怎么把表格第二列固定","怎么换掉我的壁纸","如何给PDF添加水印","在哪儿修改设置","这个界面打不开怎么办","能不能总结下刚才的讨论","能概括下会议重点吗","怎么关掉这个提示","如何开启动画"):
   self.assertEqual(tone.quiet_reason(msg),"help",msg)
  for msg in ("你好大的脸","我这张嘴得去上保险","还不如直接退群","这钱我先替你花了","我都没面试，怎么会落选","别装了","你就不能说点人话吗","怎么把话说得这么漂亮","谢谢你把我气笑了","我早就学会了","你先猜是谁","请猜人名","好啊，谢谢你把我气笑了"):
   self.assertFalse(tone.quiet_reason(msg),msg)
 async def test_hook(self):
  for key in ('greeting','care','stop','help','disabled','othergroup','command','deferred','facts','otherpersona'):
   cfg,_=learning_config.unpack({})
   cfg.update(qq_tone_guard=key!='disabled',qq_brief_mode=True,enable_style_learning=True,qq_demo_enabled=True,recall_enabled=True,style_clip_transfer_enabled=True,public_persona_id='p',qq_plain_prompt='PLAIN')
   msg={'greeting':'晚安','care':'我真的很难受','stop':'先别猜是谁','command':'/测试','facts':'黎曼猜想怎么证明'}.get(key,'怎么打开设置')
   ev=N(get_group_id=lambda:'g',get_message_str=lambda:msg,unified_msg_origin='origin',message_obj=N(message=[Plain(msg)]))
   extras={};ev.get_extra=extras.get;ev.set_extra=extras.__setitem__
   coop=Mock()
   coop.identity.return_value=True
   coop.matches_group.return_value=key!='othergroup'
   coop.defer.return_value=key=='deferred'
   coop.marker_present.return_value=False
   coop.examples.return_value=False
   fb=Mock(coop=coop)
   fb.advice.return_value=('',{})
   fb.coach.guidance.return_value=''
   p=N(_defaults=AsyncMock(),config=cfg,context=None,exchange=N(query=AsyncMock(return_value={'公开知识':'knowledge'}),valid=AsyncMock(return_value=True)),feedback=fb,weights=Mock())
   req=N(system_prompt='persona',prompt='msg',extra_user_content_parts=[])
   with patch.object(main,'selected',AsyncMock(return_value='other' if key=='otherpersona' else 'p')),patch.object(partners,'retrieve',return_value=''),patch.object(partners,'private_scope',return_value='test'),patch.object(partners,'passive_terms',return_value=''),patch.object(dialogue_bank,'select',AsyncMock(return_value=None)) as selector:
    for _ in range(2):await main.TodayLearning.apply_external_style(p,ev,req)
    self.assertEqual(sum(p.text=='PLAIN' for p in req.extra_user_content_parts),int(key in ('greeting','help','care','stop')),key)
    if key in ('command','otherpersona'):
     p.exchange.query.assert_not_awaited()
     continue
    self.assertEqual(p.exchange.query.await_count,1)
    self.assertTrue(any('knowledge' in part.text for part in req.extra_user_content_parts))
    if key in ('greeting','help','care','stop','deferred','facts'):
     self.assertFalse(p.exchange.query.await_args.kwargs['style_allowed'])
     selector.assert_not_awaited()
     self.assertFalse(extras.get('_today_chat_brief'))
    if key=='disabled':
     self.assertTrue(p.exchange.query.await_args.kwargs['style_allowed'])
 def test_speakers(self):
  head="=== 历史消息上下文 ===\n"
  end="=== 以上全部是历史消息，你已经处理过了，不要重复回答 ==="
  src=head+"[2026-12-27 周日 01:04:00] 甲(ID:99): 嗯\n乙(ID:115): 同意\n【禁止重复-你的历史回复】我(ID:21): 你好\n"+end+"现在呢"
  dst=tone.mark_speakers(src,115,21)
  self.assertIn('〔本轮对方〕乙',dst)
  self.assertIn('〔其他群友〕[',dst)
  self.assertIn('〔你自己〕【',dst)
  import re
  self.assertEqual(re.sub("〔[^〕]+〕","",dst),src)
  for value in (None,"",end+head,src+end,head+src,dst,head+"甲(ID:115): 你好\n"+end):
   self.assertEqual(tone.mark_speakers(value,115,21),value)
  self.assertEqual(tone.mark_speakers(src,None,21),src)
 def test_memory(self):
  msg="a\n\n=== 背景信息 ===\nb\n\n(这些信息可能对理解当前对话有帮助，请自然地融入到你的回答中，而不要明确提及)"
  self.assertTrue(tone.has_group_memory(msg))
  for s in ("",None,msg[:-2],msg+msg,msg.replace('\nb\n','\n\n')):
   self.assertFalse(tone.has_group_memory(s))
 async def test_live_shape(self):
  head="=== 历史消息上下文 ===\n"
  end="=== 以上全部是历史消息，你已经处理过了，不要重复回答 ==="
  memory="\n\n=== 背景信息 ===\n一条群记忆\n\n(这些信息可能对理解当前对话有帮助，请自然地融入到你的回答中，而不要明确提及)"
  for allowed,source in ((True,True),(False,True),(True,False)):
   cfg,_=learning_config.unpack({})
   cfg.update(qq_memory_scope=allowed,qq_brief_mode=True,enable_style_learning=True,qq_demo_enabled=False,recall_enabled=False,style_clip_transfer_enabled=True,public_persona_id='p',qq_memory_prompt='HISTORY_CHECK')
   msg='我们家新添个会赚钱的'
   extras={'_group_chat_plus_request':source}
   ev=N(get_group_id=lambda:'g',get_message_str=lambda:msg,get_sender_id=lambda:'23',get_self_id=lambda:'92',unified_msg_origin='o',message_obj=N(message=[Plain(msg)]),get_extra=extras.get,set_extra=extras.__setitem__)
   coop=Mock()
   coop.identity.return_value=True
   coop.matches_group.return_value=True
   coop.defer.return_value=False
   coop.marker_present.return_value=False
   coop.examples.return_value=False
   fb=Mock(coop=coop)
   fb.advice.return_value=('',{})
   fb.coach.guidance.return_value=''
   p=N(_defaults=AsyncMock(),config=cfg,context=None,exchange=N(query=AsyncMock(return_value={'语气':'随口接'})),feedback=fb,weights=Mock())
   src=head+"甲(ID:22): 买基金亏了\n乙(ID:23): 今天好热\n"+end+msg+memory
   req=N(system_prompt='persona',prompt=src,extra_user_content_parts=[])
   with patch.object(main,'selected',AsyncMock(return_value='p')),patch.object(partners,'retrieve',return_value=''),patch.object(partners,'private_scope',return_value='demo'),patch.object(partners,'passive_terms',return_value=''):
    for _ in range(2):await main.TodayLearning.apply_external_style(p,ev,req)
   self.assertTrue(extras.get('_today_chat_brief'))
   self.assertEqual(req.system_prompt.count('HISTORY_CHECK'),int(allowed and source))
   self.assertIn(memory,req.prompt)
   self.assertEqual(req.prompt.count('〔本轮对方〕'),int(allowed and source))
   self.assertEqual(req.prompt.count('〔其他群友〕'),int(allowed and source))
   self.assertEqual(req.prompt.replace('〔本轮对方〕','').replace('〔其他群友〕',''),src)
 def test_vocative_scope(self):
  for msg in ("你这家伙","小饼干，你这小子","神仙你这家伙！","你这货啊"):
   self.assertTrue(tone.playful_address(msg),msg)
  for msg in ("你这东西怎么上传","你这玩意儿能吃吗","你这家伙懂电脑吗","他说“你这家伙”","你这东西是哪个版本","你这货多少钱"):
   self.assertFalse(tone.playful_address(msg),msg)
 def test_verified_preset(self):
  head='群成员说：晚安\n\n=== 背景信息 ===\n记忆保持原样'
  end='\n=== 预设对话 ===\n用户: hello\nAI: ok\n\n'
  payload=head+end
  row=dict(name="p",_begin_dialogs_processed=[dict(role='user',content='hello'),dict(role='assistant',content='ok')])
  manager=N(get_persona_v3_by_id=lambda name:row)
  self.assertEqual(tone.without_presets(payload,manager,'p'),head)
  self.assertEqual(len(row['_begin_dialogs_processed']),2)
  for s in (end,head,payload+'a',payload+end,payload.replace('hello','other'),None):
   self.assertEqual(tone.without_presets(s,manager,'p'),s)
  for m in (None,N(get_persona_v3_by_id=Mock(side_effect=LookupError)),N(get_persona_v3_by_id=lambda n:{})):
   self.assertEqual(tone.without_presets(payload,m,'p'),payload)
  self.assertEqual(tone.without_presets(payload,manager,'q'),payload)
 def test_address_header(self):
  mid='=== 以上全部是历史消息，你已经处理过了，不要重复回答 ===\n甲同学(ID:198): 甲同学说自己不想吃饭'
  head='\n\n[系统信息-当前对话对象] 甲同学（ID:198）\n注意：历史中有多个用户发言，你是和 甲同学 在对话，围绕ta的话题展开回复。\n'
  tail='\n\n[对话对象确认] 你正在和 甲同学（ID:198）对话，看看这个'
  src=head+mid+tail
  dst=tone.focus_address(src,198,'甲同学')
  self.assertIn(mid,dst)
  self.assertEqual(dst.count('ID:198'),3)
  self.assertEqual(dst.count('本轮群友'),3)
  history='=== 历史消息上下文 ===\n[02:18] 甲同学(ID:198): 甲同学你好\n甲同学(ID:51): 怎么了\n'
  focused=tone.focus_address(head+history+mid+tail,198,'甲同学')
  self.assertIn("本轮群友(ID:198): 甲同学你好",focused)
  self.assertIn("甲同学(ID:51): 怎么了",focused)
  self.assertIn(mid,focused)
  for text in (None,'',dst,mid+tail,src+tail,head+mid,tail+mid+head):
   self.assertEqual(tone.focus_address(text,198,'甲同学'),text)
  for sender,nick in ((1,'甲同学'),(198,''),(198,'乙'),(198,None)):
   self.assertEqual(tone.focus_address(src,sender,nick),src)

class CheckEvidence(unittest.TestCase):
 def test_scope(self):
  self.assertTrue(tone.evidence_hint("刚才你发了几条"))
  self.assertTrue(tone.evidence_hint("这个词什么意思"))
  self.assertFalse(tone.evidence_hint("你几个意思"))
  self.assertFalse(tone.evidence_hint("我有几个朋友"))
