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
