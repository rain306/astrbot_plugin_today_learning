"""Optional, instance-local Bilibili integration. Upstream owns timers and publishing."""

import asyncio
from copy import copy

from astrbot.api import logger

from .meme_bridge import adapter


class Comments:
    def __init__(self, api, bridge):
        self.api = api
        self.bridge = bridge

    def __getattr__(self, k):
        return getattr(self.api, k)

    async def hot_comments(self, video, *args, **kwargs):
        # Observe only the response the upstream reader already requested.
        fetch = self.api._get_json
        found = {}

        async def capture(path, *a, **kw):
            result = await fetch(path, *a, **kw)
            if path == "/x/v2/reply" and isinstance(result, dict):
                data = result.get("data") or {}
                if isinstance(data, dict):
                    for group in (
                        data.get("top"),
                        data.get("replies"),
                        [
                            (data.get("upper") or {}).get("top")
                            if isinstance(data.get("upper"), dict)
                            else None
                        ],
                    ):
                        for row in group if isinstance(group, list) else ():
                            if not isinstance(row, dict) or not isinstance(
                                row.get("content"), dict
                            ):
                                continue
                            pics = row["content"].get("pictures")
                            if isinstance(pics, list):
                                found[
                                    str(row.get("rpid_str") or row.get("rpid") or "")
                                ] = [
                                    p["img_src"]
                                    for p in pics[:4]
                                    if isinstance(p, dict)
                                    and isinstance(p.get("img_src"), str)
                                ]
            return result

        proxy = Comments(self.api, self.bridge)
        proxy._get_json = capture
        rows = await type(self.api).hot_comments(proxy, video, *args, **kwargs)
        try:
            candidates = [r for r in rows if found.get(str(r.rpid))]
            for r in candidates[:2]:
                if self.bridge.offer(video.bvid, r, found[str(r.rpid)]):
                    break
        except Exception as exc:
            logger.warning("B站图片候选跳过 (%s)", type(exc).__name__)
        return rows


class _MixedFeed:
    """Keep the recommendation limit local to the mixed reader."""

    def __init__(self, api):
        self.api = api

    def __getattr__(self, name):
        return getattr(self.api, name)

    async def recommend(self, page_size=30):
        size = max(1, min(20, int(page_size)))
        try:
            return await self.api.recommend(size)
        except Exception as exc:
            # Whale 0.2.x classifies a bad page size as BiliAuthError.
            if type(exc).__name__ not in ("BiliAuthError", "BiliError") or getattr(
                exc, "code", None
            ) not in (-400, "-400"):
                raise
            logger.warning("B 站推荐流请求错误（-400），本轮继续读取关键词候选。")
            return []


def extend(runner, bridge, host):
    cfg = bridge.owner.config
    if (
        cfg.get("use_meme_manager")
        and cfg.get("collect_bilibili")
        and cfg.get("bili_comment_memes")
        and hasattr(runner.api, "_get_json")
    ):
        runner.api = Comments(runner.api, bridge)
    mixed = cfg.get("bili_merge_feeds")
    minimum = int(cfg.get("bili_min_plays", 0))
    if mixed or minimum:
        original = runner.collect_candidates

        async def collect():
            if mixed and runner.cfg.get("content", {}).get("keywords"):
                rows = []
                for src in ("recommend", "keywords"):
                    view = copy(runner)
                    view.cfg = dict(runner.cfg)
                    view.cfg["content"] = dict(view.cfg["content"], source=src)
                    if src == "recommend":
                        view.api = _MixedFeed(runner.api)
                    rows.extend(await type(runner).collect_candidates(view))
                rows = sorted(
                    {v.bvid: v for v in rows}.values(),
                    key=lambda v: (v.play or 0, v.pubdate or 0),
                    reverse=True,
                )
            else:
                rows = await original()
            return [v for v in rows if not v.play or v.play >= minimum][:40]

        runner.collect_candidates = collect
    if cfg.get("bili_one_pick") or cfg.get("bili_take_whale"):
        diaries, run = runner._write_diaries, runner.run
        selected = []

        async def observe(day, results, *a, **kw):
            selected[:] = results[:1]
            if cfg.get("bili_take_whale") and bridge.active:
                try:
                    bridge.owner.course.offer([r.video.bvid for r in results])
                except Exception as ex:
                    logger.warning("精选交接暂不可用 (%s)", type(ex).__name__)
            return await diaries(day, results, *a, **kw)

        async def summarize(*a, **kw):
            selected.clear()
            result = await run(*a, **kw)
            if (
                not cfg.get("bili_one_pick")
                or not selected
                or not result.picked
                or result.shared
            ):
                return result
            try:
                item = selected[0]
                video = item.video
                line = (
                    str(item.one_liner or item.why or video.title)
                    .strip()
                    .replace("\n", " ")[:125]
                )
                if line:
                    result.summary = f"{line}  {video.bvid}"
            except Exception:
                pass
            return result

        runner._write_diaries = observe
        runner.run = summarize
    return runner


class WhaleAdapter:
    def __init__(self, owner):
        self.owner = owner
        self.bound = None
        self.media = None
        self.pending = None
        self.active = True
        self.task = None

    def offer(self, bvid, r, urls):
        if not self.active or self.pending and not self.pending.done():
            return False

        async def send():
            try:
                slot = self.owner.context.get_registered_star("meme_manager")
                if not slot or not slot.activated:
                    return
                if not self.media or self.media.plugin is not slot.star_cls:
                    self.media = adapter(self.owner.context)
                if self.media:
                    await asyncio.wait_for(
                        self.media.collect(
                            {
                                "source": "bilibili",
                                "source_id": f"{bvid}:{r.rpid}",
                                "images": urls,
                            }
                        ),
                        12,
                    )
            except Exception as exc:
                logger.warning("B站表情收录暂不可用 (%s)", type(exc).__name__)

        self.pending = asyncio.create_task(send())
        return True

    def detach(self):
        if self.bound:
            host, fn, previous = self.bound
            if getattr(host, "_make_runner", None) is fn:
                if previous is None:
                    del host._make_runner
                else:
                    host._make_runner = previous
            self.bound = None

    def refresh(self):
        slot = self.owner.context.get_registered_star("astrbot_plugin_bili_whale")
        host = (
            getattr(slot, "star_cls", None)
            if getattr(slot, "activated", False)
            else None
        )
        if self.bound and self.bound[0] is host:
            # Do not overwrite another plugin's newer adapter.
            return
        self.detach()
        if host is None or not callable(getattr(host, "_make_runner", None)):
            return
        if str(getattr(slot, "version", "")).lstrip("v") not in ("0.2.3", "0.2.2"):
            return
        original = host._make_runner

        async def create(*a, **kw):
            runner = await original(*a, **kw)
            if not self.active:
                return runner
            # Keep the upstream runner untouched if any optional adapter fails.
            try:
                return extend(copy(runner), self, host)
            except Exception as exc:
                logger.warning("B站附加功能未启用 (%s)", type(exc).__name__)
                return runner

        previous = vars(host).get("_make_runner")
        host._make_runner = create
        self.bound = host, create, previous
        logger.info("已连接养鱼刷B站，使用原生定时器和记忆策略")

    async def watch(self):
        while True:
            try:
                self.refresh()
            except Exception as exc:
                logger.warning("B站适配暂不可用 (%s)", type(exc).__name__)
            await asyncio.sleep(4)

    async def stop(self):
        self.active = False
        self.detach()
        tasks = [t for t in (self.task, self.pending) if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
