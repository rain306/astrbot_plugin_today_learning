"""Bounded background archiving for selected groups and forums."""

import asyncio
import re
import sqlite3
from contextlib import closing

from astrbot.api import logger
from astrbot.api.message_components import Json

from .integrations import IntegrationError, ShareDocument, read_share
from .tieba import TiebaError, read_forum, read_thread

_HAS_LINK = re.compile(r"https?://", re.IGNORECASE)
_MAX_FORUMS = 8
_MAX_POSTS_PER_CYCLE = 8


def _configured_list(value):
    return (
        [str(item).strip() for item in value if item] if isinstance(value, list) else []
    )


class AutoArchive:
    def __init__(self, plugin):
        self.plugin = plugin
        self.queue = asyncio.Queue(maxsize=32)
        self.tasks = []
        self.poll_lock = asyncio.Lock()
        self.state = plugin.catalog.directory / "auto-state.sqlite3"

    def start(self):
        if not self.tasks:
            self.tasks = [
                asyncio.create_task(self._capture_loop()),
                asyncio.create_task(self._poll_loop()),
            ]

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        while not self.queue.empty():
            self.queue.get_nowait()
            self.queue.task_done()

    def capture(self, event):
        if not self._capture_allowed(event):
            return
        text = (event.message_str or "").lstrip()
        if text.startswith(("/", "／")):
            return
        if not _HAS_LINK.search(text) and not any(
            isinstance(part, Json) for part in event.get_messages()
        ):
            return
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            logger.debug("群资料库自动收录队列已满")

    def _capture_allowed(self, event):
        groups = _configured_list(self.plugin.config.get("auto_capture_groups"))
        sender = str(event.get_sender_id() or "")
        raw = getattr(event.message_obj, "raw_message", None)
        raw_sender = raw.get("sender") if isinstance(raw, dict) else None
        bot = isinstance(raw_sender, dict) and raw_sender.get("is_bot")
        sent = isinstance(raw, dict) and raw.get("post_type") == "message_sent"
        return (
            bool(groups)
            and event.get_platform_name() == "aiocqhttp"
            and str(event.get_group_id() or "") in groups
            and sender
            and sender != str(event.get_self_id() or "")
            and not bot
            and not sent
            and bool(self.plugin._knowledge_base_id())
        )

    async def _capture_loop(self):
        while True:
            event = await self.queue.get()
            try:
                if self._capture_allowed(event):
                    kb_id = self.plugin._knowledge_base_id()
                    async with asyncio.timeout(35):
                        document = await read_share(self.plugin.context, event)
                    if document.title.strip() or document.text.strip():
                        await self.plugin._persist_document(document, kb_id)
            except IntegrationError:
                pass
            except Exception as exc:
                logger.warning(f"群资料库自动收录失败 ({type(exc).__name__})")
            finally:
                self.queue.task_done()

    def _seen(self, kb_id, thread_id, mark=False):
        self.state.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.state)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS tieba_seen "
                "(kb_id TEXT NOT NULL, thread_id INTEGER NOT NULL, PRIMARY KEY(kb_id, thread_id))"
            )
            if mark:
                db.execute(
                    "INSERT OR IGNORE INTO tieba_seen VALUES (?, ?)", (kb_id, thread_id)
                )
                return True
            return (
                db.execute(
                    "SELECT 1 FROM tieba_seen WHERE kb_id = ? AND thread_id = ?",
                    (kb_id, thread_id),
                ).fetchone()
                is not None
            )

    async def poll_once(self):
        async with self.poll_lock:
            kb_id = self.plugin._knowledge_base_id()
            forums = list(
                dict.fromkeys(_configured_list(self.plugin.config.get("tieba_forums")))
            )[:_MAX_FORUMS]
            if (
                not self.plugin.config.get("auto_tieba_enabled")
                or not kb_id
                or not forums
            ):
                return 0
            archived = 0
            reviewed = 0
            for forum in forums:
                try:
                    threads = await read_forum(forum, forums, limit=5)
                except Exception as exc:
                    logger.warning(f"群资料库定时读吧失败 ({type(exc).__name__})")
                    continue
                for item in threads:
                    if await asyncio.to_thread(self._seen, kb_id, item.thread_id):
                        continue
                    reviewed += 1
                    try:
                        thread = await read_thread(item.url, forums)
                    except (TiebaError, TimeoutError):
                        if reviewed >= _MAX_POSTS_PER_CYCLE:
                            return archived
                        continue
                    document = ShareDocument(
                        url=thread.url,
                        platform=f"贴吧 · {thread.forum}吧",
                        title=thread.title,
                        author="",
                        text=thread.text,
                        content_kind="主帖",
                    )
                    _, success = await self.plugin._persist_document(document, kb_id)
                    if success:
                        await asyncio.to_thread(
                            self._seen, kb_id, thread.thread_id, True
                        )
                        archived += 1
                    if reviewed >= _MAX_POSTS_PER_CYCLE:
                        return archived
            return archived

    async def _poll_loop(self):
        while True:
            active = self.plugin.config.get("auto_tieba_enabled")
            if active:
                try:
                    count = await self.poll_once()
                    logger.info(f"群资料库定时读吧完成，收录 {count} 篇")
                except Exception as exc:
                    logger.warning(f"群资料库定时读吧失败 ({type(exc).__name__})")
            minutes = self.plugin.config.get("auto_tieba_interval_minutes", 30)
            interval = (
                max(5, min(minutes, 1440)) * 60 if isinstance(minutes, int) else 1800
            )
            await asyncio.sleep(interval if active else 30)
