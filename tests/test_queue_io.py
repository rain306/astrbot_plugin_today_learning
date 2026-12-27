import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

from astrbot_plugin_today_learning import queue_io


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "queue.json"
        self.read = Mock(side_effect=lambda p: json.loads(p.read_text(encoding="utf8")))

    def test_idle_until_same_size_replacement(self):
        self.path.write_text('{"a":{"status":{}}}', encoding="utf8")
        stamp, jobs = queue_io.read_pending(self.path, self.read, None)
        self.assertIsNone(jobs)
        self.assertIsNotNone(stamp)
        self.assertEqual(queue_io.read_pending(self.path, self.read, stamp), (stamp, None))
        self.read.assert_called_once_with(self.path)

        replacement = self.path.with_suffix(".tmp")
        replacement.write_text('{"a":{"source":{}}}', encoding="utf8")
        replacement.replace(self.path)
        self.assertEqual(
            queue_io.read_pending(self.path, self.read, stamp),
            (None, {"a": {"source": {}}}),
        )

    def test_pending_rechecked_without_a_file_change(self):
        jobs = {"a": {"source": {}, "retry_at": 100}, "b": {"status": "done"}}
        self.path.write_text(json.dumps(jobs), encoding="utf8")
        stamp = None
        for _ in range(2):
            stamp, pending = queue_io.read_pending(self.path, self.read, stamp)
            self.assertEqual(pending, jobs)
            self.assertIsNone(stamp)
        self.assertEqual(self.read.call_count, 2)

    def test_change_during_read_does_not_cache_stale_state(self):
        def read_then_enqueue(path):
            path.write_text('{"new":{"source":{}}}', encoding="utf8")
            return {}

        self.path.write_text("{}", encoding="utf8")
        self.assertEqual(queue_io.read_pending(self.path, read_then_enqueue, None), (None, None))
        _, jobs = queue_io.read_pending(self.path, self.read, None)
        self.assertIn("new", jobs)

    def test_commit_retires_only_saved_entries_after_success(self):
        ready = self.path.with_name("ready.json")
        later = self.path.with_name("later.json")
        ready.touch()
        later.touch()
        write = Mock(side_effect=OSError("write failed"))
        jobs = {"ready": {"source": {}}}
        with self.assertRaises(OSError):
            queue_io.commit_inbox(write, self.path, jobs, [ready])
        self.assertTrue(ready.exists())
        write.side_effect = None
        queue_io.commit_inbox(write, self.path, jobs, [ready])
        write.assert_called_with(self.path, jobs)
        self.assertFalse(ready.exists())
        self.assertTrue(later.exists())


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_waits_for_started_write(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        finished = threading.Event()

        def write():
            loop.call_soon_threadsafe(started.set)
            if release.wait(5):
                finished.set()

        task = asyncio.create_task(queue_io.finish_io(write))
        try:
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        self.assertTrue(finished.is_set())
