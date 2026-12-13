"""Run with the plugin parent and AstrBot on PYTHONPATH."""

import unittest
from unittest.mock import patch

from astrbot_plugin_today_learning import learning_config, wide_screen


class TestLearningDefaults(unittest.TestCase):
    def test_blank_sources(self):
        cfg, _ = learning_config.unpack({})
        self.assertFalse(cfg["bili_learning_enabled"])
        self.assertFalse(cfg["bili_video_ids"])
        self.assertFalse(cfg.get("bili_source_tag"))
        self.assertFalse(cfg.get("bili_wide_provider"))

    def test_batch_is_not_a_daily_limit(self):
        self.assertEqual(wide_screen.width(dict(bili_wide_screen=False)), 1)
        self.assertEqual(
            wide_screen.width(dict(bili_wide_screen=True, bili_wide_batch_size=4)), 4
        )

    def test_duplicate_and_missing_ids_are_not_accepted(self):
        jobs = [{"source": str(i)} for i in range(3)]
        with patch.object(
            wide_screen, "validate_screen", side_effect=lambda source, row: source
        ):
            result = wide_screen.parse('[{"id":1},{"id":1},{"id":2}]', jobs)
            self.assertEqual(result, {2: "1"})
