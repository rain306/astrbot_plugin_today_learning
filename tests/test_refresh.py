import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from astrbot_plugin_today_learning import activity_sync, recall
from astrbot_plugin_today_learning.public_voice import file_for, scope


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = dict(public_persona_id="one", tieba_learning_forums=["test"])
        self.provider = NS(get_embeddings=AsyncMock(side_effect=lambda texts: [[1., 2.]] * len(texts)))
        plugin = NS(config=self.cfg, catalog=NS(directory=self.root),
                    context=NS(get_all_embedding_providers=lambda: [self.provider]))
        self.r = recall.Recall(plugin)
        self.r.model = AsyncMock(return_value=(self.provider, "test"))
        self.source = self.root / "tieba-sources" / "post.json"
        self.write(self.source, dict(topic="test", url="test", title="主题", excerpt="今天又是星期天"))

    def write(self, file, value):
        file.parent.mkdir(exist_ok=True, parents=True)
        tmp = file.with_suffix(".tmp")
        tmp.write_text(json.dumps(value), encoding="utf8")
        tmp.replace(file)

    async def test_concurrent_and_same_size_replace(self):
        with patch.object(self.r, "read", wraps=self.r.read) as read:
            await asyncio.gather(self.r.refresh(), self.r.refresh(), self.r.refresh())
            self.assertEqual(read.call_count, 1)
            self.write(self.source, dict(topic="test", url="test", title="主题", excerpt="今天又是星期三"))
            await self.r.refresh()
            self.assertEqual(self.r.cache[1][0][-1], "今天又是星期三")
            self.assertEqual(read.call_count, 2)
            self.assertEqual(self.provider.get_embeddings.await_count, 2)
            self.cfg["tieba_learning_forums"] = []
            await self.r.refresh()
            self.assertIsNone(self.r.cache)

    async def test_retire_and_scope(self):
        path = file_for(self.r.plugin)
        self.write(path, {"a": {"sample": {"technique": "反问"}}})
        await self.r.refresh()
        self.assertEqual(len(self.r.cache[1]), 2)
        self.write(path, {})
        await self.r.refresh()
        self.assertEqual(len(self.r.cache[1]), 1)
        self.cfg["public_persona_id"] = "two"
        await self.r.refresh()
        self.assertEqual(self.r.ready_scope, scope(self.cfg))
        self.r.cache = None
        await self.r.refresh()
        self.assertIsNotNone(self.r.cache)
        self.r.model.return_value = self.provider, "changed"
        await self.r.refresh()
        self.assertEqual(self.r.cache[0], "changed")

    async def test_embedding_retry(self):
        self.provider.get_embeddings.side_effect = [TimeoutError(), [[1., 2.]]]
        with self.assertRaises(TimeoutError):
            await self.r.refresh()
        await self.r.refresh()
        self.assertEqual(len(self.r.cache[1]), 1)

    def test_archive_supplement_and_new_document(self):
        sid = scope(self.cfg)
        folder = self.root / "video-library" / sid[8:]
        key = "BV1234567890"
        self.write(folder / "index.json", {key: {"status": "ready"}})
        before = recall.source_stamp(self.root, sid, None)
        for f in (folder / key / "lookup.json", folder / key / "supplement/candidates.json",
                  self.root / "documents/new.md"):
            self.write(f, {})
            now = recall.source_stamp(self.root, sid, None)
            self.assertNotEqual(before, now)
            before = now

    async def test_idle_and_delayed_retry(self):
        path = self.root / "events.json"
        ex = NS(lock=asyncio.Lock(), path=lambda: path, p=NS(config=self.cfg),
                valid=AsyncMock(return_value=True))
        sync = activity_sync.Sync(ex)
        self.write(path, {"x": {"sync": "done"}})
        with patch.object(activity_sync, "load", wraps=activity_sync.load) as read:
            await sync.flush()
            await sync.flush()
            self.assertEqual(read.call_count, 1)
            for state in ("pending", "sending"):
                self.write(path, {"x": {"sync": state, "due": 9999999999}})
                await sync.flush()
                await sync.flush()
                self.assertIsNone(sync._idle)
            self.assertEqual(read.call_count, 5)
