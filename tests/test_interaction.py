"""Synthetic QQ events only. No external service, accounts or message dispatch."""

import unittest
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from astrbot.api.message_components import (
    At,
    Face,
    Image,
    Plain,
    Poke,
    Record,
    Reply,
    Video,
)
from astrbot_plugin_today_learning import (
    interaction as ix,
    learning_config,
    main,
    partners,
)


def event(*chain, raw=()):
    extra = {}
    return NS(
        message_obj=NS(
            message=chain,
            timestamp=datetime(2024, 6, 2, 10, 1).timestamp(),
            raw_message={"message": raw},
        ),
        get_sender_id=lambda: "3",
        get_self_id=lambda: "5",
        get_group_id=lambda: "4",
        get_extra=extra.get,
        set_extra=extra.__setitem__,
        get_message_str=lambda: "",
        unified_msg_origin="mock",
    )


def envelope(history):
    return (
        "prefix" + ix.START + "\n" + history + "\n" + ix.END + "current\nquoted\nbatch"
    )


OLD = "[2024-06-01 周六 23:57:00] 甲(ID:3): old"
LAST = "[2024-06-02 周日 10:00:01] 甲(ID:3): recent"
OTHER = "[2024-06-02 周日 10:00:12] 乙(ID:8): nearby"
PROMPT = envelope(OLD + "\n" + LAST)


class TestInteractions(unittest.IsolatedAsyncioTestCase):
    def test_gestures(self):
        for part, kind in [
            (Poke(id="5"), "poke"),
            (Face(id=4), "face"),
            (At(qq="5"), "mention"),
        ]:
            self.assertEqual(ix.signal(event(part), {}).kind, kind)
            self.assertIsNone(ix.signal(event(part), {"qq_gesture_enabled": False}))
        for parts in [
            (Poke(id="1"),),
            (Poke(id="5"), Plain("text")),
            (At(qq="1"), Face(id=2)),
            (Plain("[ComponentType.Poke]"),),
            (Plain("audio transcript"),),
            (),
        ]:
            self.assertIsNone(ix.signal(event(*parts), {}))

    def test_attachment_presence_is_not_its_content(self):
        for part in (
            Image(file="private"),
            Video(file="private"),
            Record(file="private"),
        ):
            e = event(At(qq="5"), part, Plain("caption"))
            action = ix.signal(e, {})
            self.assertNotIn("private", str(action))
            self.assertEqual((action.kind, action.caption), ("media", "caption"))
            self.assertEqual(ix.project(e, {}, PROMPT, action), (PROMPT, None))
            self.assertIsNone(ix.signal(e, {"qq_media_enabled": False}))
            self.assertIsNone(ix.signal(event(Plain("/command"), part), {}))
        for kind in ("json", "xml", "file", "mface"):
            a = ix.signal(event(raw=[{"type": kind, "data": {"value": "private"}}]), {})
            self.assertEqual(a.kind, "media")
            self.assertNotIn("private", a.label)

    def test_time_and_speaker(self):
        ev = event(Face(id=1))
        a = ix.signal(ev, {})
        cut, recent = ix.project(ev, {}, PROMPT, a)
        self.assertTrue(recent)
        self.assertNotIn("old", cut)
        self.assertIn("recent", cut)
        self.assertTrue(cut.endswith("current\nquoted\nbatch"))
        for stale in (OLD, LAST + "\n" + OTHER):
            new, recent = ix.project(ev, {}, envelope(stale), a)
            self.assertFalse(recent)
            self.assertNotIn("nearby", new)
            self.assertNotIn("old", new)
        for unknown in (
            PROMPT + ix.END,
            "nothing",
            envelope("unstamped"),
            envelope(LAST.replace("10:00", "11:00")),
        ):
            self.assertEqual(ix.project(ev, {}, unknown, a), (unknown, None))
        self.assertEqual(
            ix.project(ev, {"qq_recent_chars": 0}, PROMPT, a), (PROMPT, None)
        )

    def test_quote(self):
        e = event(Reply(id="2", chain=[Face(id=1)]), Plain("caption"))
        a = ix.signal(e, {})
        self.assertTrue(a.quoted)
        self.assertEqual(ix.project(e, {}, PROMPT, a), (PROMPT, None))

    async def test_two_phases_and_dedupe(self):
        for key in (
            "gesture",
            "media",
            "photo_caption",
            "scope",
            "disabled",
            "defer",
            "other_persona",
        ):
            cfg, _ = learning_config.unpack({})
            cfg.update(
                public_persona_id="persona",
                qq_brief_mode=True,
                feedback_injection="自研优先",
                enable_style_learning=True,
                qq_gesture_enabled=key != "disabled",
                qq_media_enabled=True,
            )
            e = event(Poke(id="5"))
            if key == "media":
                e = event(Image(file="private"))
            if key == "photo_caption":
                e = event(Image(file="private"), Plain("这是谁"))
            coop = Mock()
            coop.matches_group.return_value = coop.identity.return_value = (
                key != "scope"
            )
            coop.defer.return_value = key == "defer"
            if key == "defer":
                cfg["feedback_injection"] = "只用公开资料和经历"
            p = NS(
                config=cfg,
                _defaults=AsyncMock(),
                context=NS(),
                feedback=NS(coop=coop),
                weights=Mock(),
                exchange=NS(query=AsyncMock(return_value={})),
            )
            req = NS(
                prompt=PROMPT,
                system_prompt="persona",
                extra_user_content_parts=[],
                image_urls=["attachment"],
            )
            e.set_extra("_group_chat_plus_request", True)
            selected = "other" if key == "other_persona" else "persona"
            with (
                patch.object(main, "selected", AsyncMock(return_value=selected)),
                patch.object(partners, "retrieve", return_value=""),
                patch.object(partners, "private_scope", return_value="local"),
            ):
                decision = await main.TodayLearning.group_interaction_context(
                    p, e, PROMPT
                )
                await main.TodayLearning.remember_group_source(p, e, req)
                e.set_extra("_group_chat_plus_request", None)
                for _ in range(2):
                    await main.TodayLearning.apply_external_style(p, e, req)
            self.assertEqual(req.image_urls, ["attachment"])
            self.assertEqual(decision, req.prompt)
            self.assertEqual("old" not in req.prompt, key in ("gesture", "media"))
            self.assertEqual(
                len(req.extra_user_content_parts),
                int(key in ("gesture", "media", "photo_caption")),
            )
            if key == "photo_caption":
                self.assertFalse(p.exchange.query.await_args.kwargs["style_allowed"])
            else:
                p.exchange.query.assert_not_awaited()
