from astrbot_plugin_today_learning import learning_config,voice_examples as voice
import unittest

class TestBriefChat(unittest.TestCase):
    def test_default_and_custom(self):
        for value in ("", "  ", "自定义表达"):
            cfg, defaults = learning_config.unpack({"qq_brief_hint": value})
            self.assertEqual(defaults["qq_brief_hint"], voice.CHAT)
            self.assertEqual(cfg["qq_brief_hint"], value.strip() or voice.CHAT)
        hint = voice.move("你这家伙", "互换规则中的称呼")
        self.assertTrue(hint)
        self.assertNotIn("换掉一个字", hint)

    def test_history_envelope(self):
        start = "=== 历史消息上下文 ==="
        end = "=== 以上全部是历史消息，你已经处理过了，不要重复回答 ==="
        prompt = "记忆" + start + "\n" + "甲(ID:1): 旧话题\n"*40 + "乙(ID:2): 问\n丙(ID:3): 答\n" + end + "接着呢，回顾一下"
        short = voice.recent_history(prompt, "接着呢", 24)
        self.assertNotIn("旧话题", short)
        self.assertIn("问\n丙(ID:3): 答", short)
        self.assertTrue(short.startswith("记忆"))
        self.assertTrue(short.endswith(end+"接着呢，回顾一下"))
        for text, budget in [("回顾一下", 24), ("接着呢", 0), ("无关", 24)]:
            self.assertEqual(voice.recent_history(prompt, text, budget), prompt)
        self.assertEqual(voice.recent_history(prompt+end, "接着呢", 24), prompt+end)
