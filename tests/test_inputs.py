import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from astrbot.api.message_components import Image
from astrbot.core.star.filter.command import CommandFilter

from astrbot_plugin_today_learning import vision
from astrbot_plugin_today_learning.main import TodayLearning


class InputTests(unittest.TestCase):
    def test_full_arguments(self):
        for name in (
            "view_tieba",
            "ingest_tieba",
            "draft_tieba",
            "ingest",
            "memory",
            "style",
        ):
            f = CommandFilter(
                name, handler_md=SimpleNamespace(handler=getattr(TodayLearning, name))
            )
            for text in ("", "first second third", "https://example.org/ 说明 文字"):
                args = f.validate_and_convert_params(text.split(), f.handler_params)
                self.assertEqual(list(args.values()), [text])

    def test_normalized_media(self):
        with (
            tempfile.TemporaryDirectory() as root,
            patch(
                "astrbot.core.utils.astrbot_path.get_astrbot_temp_path",
                return_value=root,
            ),
        ):
            p = Path(root) / "media_image_example.png"
            p.write_bytes(
                (Path(__file__).resolve().parents[1] / "logo.png").read_bytes()
            )
            ref = str(p)
            img = Image(file=ref, url=ref, path=ref)
            self.assertEqual(vision._picture_ref("qq", img), ("local", ref))
            self.assertIsNone(vision._picture_ref("qq", ref))
            self.assertIsNone(vision._picture_ref("qq", {"url": ref}))
            self.assertTrue(
                vision._cached_picture(ref).startswith("data:image/png;base64,")
            )
            with self.assertRaises(ValueError):
                vision._cached_picture(Path(root) / "config.json")
            with p.open("wb") as out:
                out.truncate(4194305)
            with self.assertRaises(ValueError):
                vision._cached_picture(ref)
