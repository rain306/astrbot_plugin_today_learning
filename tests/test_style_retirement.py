import unittest
from unittest.mock import AsyncMock

from astrbot_plugin_today_learning import style_retirement as sync


class TestRetirement(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.row = dict(mid=1, group=sync.key("persona:test"), url="example", source="test", topic="abc")
        self.meta = dict(source_url="example", source="test", topic="abc")

    def test_final_rejection_only(self):
        for state in ("approved", "pending", "rejected"):
            self.assertEqual(sync.matches(self.row, ("persona:test", state, self.meta)), state == "rejected")
        self.assertFalse(sync.matches(self.row, ("other", "rejected", self.meta)))

    async def test_protect_originals_and_other_personas(self):
        lm = AsyncMock()
        meta = dict(self.meta, session_id="persona:test", persona_id="test", category="external_style_idea")
        for mismatch in (dict(category="raw"), dict(persona_id="other"), dict(source_url="different")):
            lm.get_memory_record.return_value = dict(id=1, metadata={**meta, **mismatch})
            self.assertFalse(await sync.remove(lm, self.row, "test"))
        lm.delete_memory.assert_not_awaited()
        lm.get_memory_record.return_value = dict(id=1, metadata=meta)
        await sync.remove(lm, self.row, "test")
        lm.delete_memory.assert_awaited_once_with(1)
