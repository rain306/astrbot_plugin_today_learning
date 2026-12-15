from types import SimpleNamespace as NS
from unittest import TestCase
from astrbot_plugin_today_learning.cooperation import Cooperation
from astrbot_plugin_today_learning.voice_examples import continuation, reviewed, render
from astrbot_plugin_today_learning.course_archive import clip_source


class FeedbackTests(TestCase):
    def setUp(self):
        self.coop = Cooperation(NS(
            config={"zhihu_learning_platform_id": "qq"},
            zhihu_archive=NS(_learning_groups=lambda: ["12345"]),
        ))
        self.event = NS(
            get_platform_id=lambda: "qq", get_platform_name=lambda: "aiocqhttp",
            get_group_id=lambda: "12345", get_sender_id=lambda: "42",
            unified_msg_origin="qq:GroupMessage:42_12345",
        )

    def test_both_session_formats(self):
        for key in ("42_12345", "12345"):
            self.event.unified_msg_origin = "qq:GroupMessage:" + key
            self.assertTrue(self.coop.matches_group(self.event))

    def test_mismatch(self):
        for key in ("qq:GroupMessage:43_12345", "qq:GroupMessage:42_12346",
                    "other:GroupMessage:12345", "qq:FriendMessage:12345"):
            self.event.unified_msg_origin = key
            self.assertFalse(self.coop.matches_group(self.event))

    def test_continuation(self):
        e = self.event
        def cue(s, sender="42"):
            e.get_extra = lambda *_: (e.unified_msg_origin, sender, "我骑车不堵", "高峰也不堵？", s)
            return continuation(e, s)
        self.assertTrue(cue("我一般推着走"))
        self.assertFalse(cue("我一般推着走", "43"))
        self.assertFalse(cue("那你别开玩笑了"))
        self.assertFalse(cue("今天吃啥"))

    def test_verified_example(self):
        job = dict(platform="bili", sample=dict(technique="分析文字"),
                   transfer_check=dict(example_ok=False, transfer_1=True),
                   blind_counts=dict(details=[dict(verdict="win", explains=False,
                        task="问句", example="答句")]))
        self.assertEqual(reviewed(job)["expression"], "答句")
        self.assertNotIn("分析文字", render([("问句", "答句")]))
        job["blind_counts"]["details"][0]["explains"] = True
        self.assertIsNone(reviewed(job))

    def test_subtitles_keep_indices(self):
        src = clip_source(dict(dialogue=[dict(hard="看见", text="看剑")],
            topic="", title="", visual="", insight="", targets=[], reaction=["听清了"]))
        self.assertEqual(src["subtitle_variants"], [[1, "看剑"]])
        self.assertEqual(len(src["lines"]), 2)
