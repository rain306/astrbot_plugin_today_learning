"""Online read-only Bilibili sources, scoped queues and evidence for blind review."""

import asyncio
import hashlib
import html
import json
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

from astrbot.api import logger

from .access import fields
from .catalog import _atomic_text
from .learning_config import choose, generate, instructions
from .zhihu_learning import _model_json, _quoted_text

BV = re.compile(r"BV[a-zA-Z0-9]{10}")
TZ = timezone(timedelta(hours=8))


def dump(path, value):
    _atomic_text(path, json.dumps(value, ensure_ascii=False))


def load(path):
    return json.loads(path.read_text("utf8")) if path.exists() else {}


def tag(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def text(s, n=100):
    return _quoted_text(html.unescape(str(s or "")), n).strip()


def bound(v, n, lo=1):
    return max(lo, min(n, int(v)))


def parse(value):
    s = str(value).strip()
    if BV.fullmatch(s):
        return s, 1
    u = urlsplit(s)
    m = re.fullmatch(r"/video/(BV[A-Za-z0-9]{10})/?", u.path)
    if m and u.scheme == "https" and u.netloc in ("www.bilibili.com", "bilibili.com"):
        page = parse_qs(u.query).get("p", ["1"])[0]
        if page.isdigit() and 0 < int(page) <= 10000:
            return m[1], int(page)
    return None


def compact(items):
    return list(dict.fromkeys(str(i).strip() for i in items if str(i).strip()))


def page_key(bv, n):
    return bv + "#" + str(n)


def select_range(items, cfg):
    rows = list(dict.fromkeys(items))
    if cfg["bili_range"] == "指定数量":
        start = max(1, int(cfg.get("bili_start", 1))) - 1
        return rows[start : start + bound(cfg.get("bili_count", 5), 10000)]
    return rows


class Reader:
    """Only video IDs and candidate text leave the adapter."""

    def __init__(self, p):
        from bilibili_api import Credential

        self.credential = Credential(**fields(p.config, "bili", p.catalog.directory))

    def video(self, bv):
        from bilibili_api import video

        if not BV.fullmatch(bv):
            raise ValueError("BV")
        return video.Video(bvid=bv, credential=self.credential)

    async def info(self, bv):
        result = await self.video(bv).get_info()
        if result.get("bvid") != bv:
            raise ValueError("unexpected BV")
        return result

    async def collection(self, bv, page, cfg):
        if cfg["bili_range"] == "仅指定视频":
            return [(bv, page)]
        info = await self.info(bv)
        season = info.get("ugc_season") or {}
        self.titles = {
            (bv, int(row["page"])): row.get("part")
            for row in info.get("pages", [])
            if row.get("page")
        }
        ids = []
        for sec in season.get("sections") or []:
            for item in sec.get("episodes", []):
                vid = item.get("bvid") or (item.get("arc") or {}).get("bvid")
                if isinstance(vid, str) and BV.fullmatch(vid):
                    ids.append((vid, 1))
                    self.titles[(vid, 1)] = item.get("title") or (
                        item.get("arc") or {}
                    ).get("title")
        sid = int(season.get("id") or info.get("season_id") or 0)
        total = int(season.get("ep_count") or 0)
        if sid and (not ids or total > len(set(ids))):
            from bilibili_api import user

            user_id = int(season.get("mid") or info["owner"]["mid"])
            owner = user.User(user_id, credential=self.credential)
            pages = []
            for pn in range(1, 101):
                r = await owner.get_channel_videos_season(sid, pn=pn, ps=100)
                if int((r.get("meta") or {}).get("season_id") or sid) != sid:
                    raise ValueError("collection mismatch")
                self.titles.update(
                    {
                        (a["bvid"], 1): a.get("title")
                        for a in r.get("archives", [])
                        if a.get("bvid")
                    }
                )
                batch = [
                    (a["bvid"], 1)
                    for a in r.get("archives", [])
                    if BV.fullmatch(str(a.get("bvid", "")))
                ]
                if not batch or all(v in pages for v in batch):
                    break
                pages.extend(batch)
                count = int((r.get("page") or {}).get("total") or total)
                if (count and len(set(pages)) >= count) or (
                    not count and len(batch) < 100
                ):
                    break
                await asyncio.sleep(1.5)
            ids = pages or ids
            if not ids or total > len(set(ids)):
                raise ValueError("incomplete season")
        if not ids:
            ids = [
                (bv, int(row["page"]))
                for row in info.get("pages", [])
                if row.get("page")
            ] or [(bv, page)]
        return select_range(ids, cfg)

    async def listing(self, kind, value, limit):
        from bilibili_api import search, user

        if kind == "uid":
            resp = await user.User(int(value), credential=self.credential).get_videos(
                ps=limit
            )
            rows = resp.get("list", {}).get("vlist", [])
        else:
            resp = await search.search_by_type(
                value, search_type=search.SearchObjectType.VIDEO, page_size=limit
            )
            rows = resp.get("result", [])
        out = {}
        for r in rows:
            bv = str(r.get("bvid", ""))
            if not BV.fullmatch(bv) or (
                kind == "uid" and str(r.get("mid", value)) != value
            ):
                continue
            out[bv] = {
                "title": text(r.get("title")),
                "intro": text(r.get("description") or r.get("desc"), 150),
            }
        return list(out.items())[:limit]

    async def comment_page(self, aid, page):
        from bilibili_api import comment

        return await comment.get_comments(
            aid,
            comment.CommentResourceType.VIDEO,
            page_index=page,
            order=comment.OrderType.LIKE,
            credential=self.credential,
        )


class BiliCourse:
    def __init__(self, plugin):
        self.plugin = plugin
        self.arc = plugin.zhihu_archive
        self.task = None
        self.bound = ""
        self.busy = False
        self.state = {}
        self.wake = asyncio.Event()
        self.problem = ""

    def bind(self):
        from .public_voice import scope

        sid = scope(self.plugin.config)
        if not sid:
            return False
        if self.bound != sid:
            if self.busy:
                return False
            self.file = (
                self.plugin.catalog.directory / "video-queue" / (sid[8:] + ".json")
            )
            self.file.parent.mkdir(parents=True, exist_ok=True)
            self.state = load(self.file)
            self.bound = sid
        return True

    def start(self):
        if self.plugin.config.get("bili_learning_enabled") and not self.task:
            self.task = asyncio.create_task(self.loop())

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    def add(self, bv, page, source, uid=""):
        if not BV.fullmatch(bv) or not 1 <= page <= 10000:
            return
        row = self.state.setdefault("queue", {}).setdefault(
            page_key(bv, page), dict(bv=bv, page=page, source=source, uid=uid)
        )
        refs = row.setdefault("refs", [row["source"]])
        if source not in refs:
            refs.append(source)

    def offer(self, ids):
        c = self.plugin.config
        if not (
            c.get("bili_take_whale") and c.get("bili_learning_enabled") and self.bind()
        ):
            return
        for bv in ids[:8]:
            self.add(str(bv), 1, "whale")
        dump(self.file, self.state)

    def sources(self):
        cfg = self.plugin.config
        for raw in compact(cfg.get("bili_video_ids", [])):
            parsed = parse(raw)
            if parsed:
                yield "bv", parsed
        for uid in compact(cfg.get("bili_uids", [])):
            if re.fullmatch("[1-9][0-9]{0,18}", uid):
                yield "uid", uid
        for topic in compact(cfg.get("bili_topics", [])):
            if len(topic) <= 90:
                yield "topic", topic

    async def discover(self, reader, now, scan=True):
        cfg = self.plugin.config
        scans = self.state.setdefault("scans", {})
        ids = {"whale"} if cfg.get("bili_take_whale") else set()
        due = []
        for kind, val in self.sources():
            key = tag(
                [
                    kind,
                    val,
                    cfg["bili_range"],
                    cfg.get("bili_start", 1),
                    cfg.get("bili_count", 5),
                ]
                if kind == "bv"
                else [kind, val, cfg.get("bili_author_mode")]
            )
            ids.add(key)
            if scan and scans.get(key, {}).get("next", 0) <= now:
                due.append((kind, val, key))
        for kind, val, key in sorted(
            due, key=lambda v: scans.get(v[2], {}).get("next", 0)
        )[:3]:
            last = scans.setdefault(key, {})
            last["next"] = now + bound(cfg.get("bili_scan_hours", 12), 168) * 3600
            try:
                if kind == "bv":
                    for bv, n in await reader.collection(*val, cfg):
                        self.add(bv, n, key)
                    if cfg["bili_range"] != "追踪更新":
                        last["next"] = 10**12
                else:
                    rows = await reader.listing(
                        kind, val, bound(cfg["bili_candidates"], 20)
                    )
                    seen = last.get("seen", [])
                    queue = self.state.get("queue", {})
                    pool = [
                        r
                        for r in rows
                        if r[0] not in seen
                        and not queue.get(page_key(r[0], 1), {}).get("status")
                    ]
                    if pool:
                        count = bound(cfg["bili_per_source"], 10)
                        indices = _model_json(
                            await generate(
                                self.plugin.context,
                                choose(cfg, "bili_selector_provider"),
                                instructions(
                                    self.plugin.context, cfg, "style_bili_select"
                                ),
                                {
                                    "来源": kind,
                                    "主题": val if kind == "topic" else "指定作者",
                                    "最多": count,
                                    "候选": {
                                        str(i): v for i, (_, v) in enumerate(pool, 1)
                                    },
                                },
                            ),
                            500,
                        )
                        if not isinstance(indices, list) or not all(
                            type(i) is int and 1 <= i <= len(pool) for i in indices
                        ):
                            raise ValueError("choice")
                        for n in list(dict.fromkeys(indices))[:count]:
                            self.add(
                                pool[n - 1][0], 1, key, val if kind == "uid" else ""
                            )
                    last["seen"] = list(dict.fromkeys([b for b, _ in rows] + seen))[
                        :1000
                    ]
                    if kind == "uid" and cfg["bili_author_mode"] != "追踪更新" and rows:
                        last["next"] = 10**12
                last.pop("error", None)
            except Exception as error:
                last["error"] = type(error).__name__
                logger.warning(
                    "视频来源 %s 本轮未更新 (%s)", kind, type(error).__name__
                )
            dump(self.file, self.state)
        return ids

    async def tick(self):
        if self.busy:
            return
        await self.plugin._defaults()
        if not self.bind() or self.busy:
            return
        self.busy = True
        try:
            await self._tick()
        finally:
            self.busy = False

    def paused(self):
        return self.state.get("paused", False) if self.bind() else True

    def reason(self):
        c = self.plugin.config
        if not self.bind():
            return "等待人格"
        if not c.get("bili_learning_enabled"):
            return "视频学习开关已关闭"
        if self.paused():
            return "已暂停"
        if int(c.get("bili_video_limit", 1)) <= 0:
            return "视频解析已暂停"
        from .video_store import budget_state, owner_dir

        budget = budget_state(owner_dir(self.plugin.catalog.directory, self.bound), c)
        if budget["reason"]:
            return budget["reason"]
        if not c.get("bili_vision_provider") or not c.get("bili_audio_provider"):
            return "请选择视频视觉和语音转写模型"
        if not self.plugin.context.get_all_embedding_providers() or not c.get(
            "recall_enabled"
        ):
            return "请配置向量模型并开启原文检索"
        if "style_adoption" not in self.arc._learning_channels():
            return "请开启表达学习和自动采纳"
        if not list(self.sources()) and not c.get("bili_take_whale"):
            return "请先选择学习来源"
        return ""

    def unfinished(self):
        from .video_store import ident, owner_dir

        if not self.plugin.config.get("bili_serial", True):
            return ""
        index = load(
            owner_dir(self.plugin.catalog.directory, self.bound) / "index.json"
        )
        for key, entry in index.items():
            if not entry.get("verified"):
                return key
        for q in self.state.get("queue", {}).values():
            if q.get("status") in ("working", "held", "deferred") or (
                q.get("charged") and q.get("status") == "waiting"
            ):
                return ident(q["bv"], q["page"])
        return ""

    async def _tick(self):
        import shutil

        from .course_archive import Archive
        from .video_reader import Page
        from .video_store import archives, ident, measure, owner_dir

        c = self.plugin.config
        if self.reason() or not self.arc.public_targets():
            return
        if not shutil.which("ffmpeg"):
            raise RuntimeError("FFmpeg")
        if shutil.disk_usage(self.plugin.catalog.directory).free < 750 * 1024**2:
            raise RuntimeError("disk")
        day = datetime.now(TZ).date().isoformat()
        if self.state.get("day") != day:
            self.state.update(day=day, used=0)
        now = time.time()
        if self.state.get("due", 0) > now:
            return
        active = self.unfinished()
        if active:
            row = load(
                owner_dir(self.plugin.catalog.directory, self.bound) / "index.json"
            ).get(active, {})
            if row.get("status") == "ready":
                return
        elif self.state["used"] >= bound(c["bili_video_limit"], 24, 0):
            return
        reader = Reader(self.plugin)
        allowed = await self.discover(reader, now, scan=not active)
        if self.reason():
            return
        before = tag(self.state)
        known = {k for k, _, _ in archives(self.plugin.catalog.directory, self.bound)}
        for item in self.state.get("queue", {}).values():
            key = ident(item["bv"], item["page"])
            if key in known:
                item.update(status="done")
                continue
            if active and key != active:
                continue
            if not allowed.intersection(item.get("refs", [item["source"]])):
                continue
            if item.get("status") in ("done", "held") or item.get("retry", 0) > now:
                continue
            if item.get("status") == "working" and not c["bili_resume"]:
                item["status"] = "held"
                continue
            if not item.get("charged"):
                if self.state.get("used", 0) >= bound(c["bili_video_limit"], 24, 0):
                    continue
                self.state["used"] += 1
                item["charged"] = day
            item.update(status="working", attempts=item.get("attempts", 0) + 1)
            self.state["due"] = now + 60 * bound(
                c.get("bili_interval_minutes", 20), 1440, 5
            )
            dump(self.file, self.state)
            try:
                from .spending import BudgetWait

                arch = Archive(self.plugin, self.bound, item)
                state = arch.index.setdefault(key, {})
                api = Page(reader, item["page"])
                whale = self.plugin.context.get_registered_star(
                    "astrbot_plugin_bili_whale"
                )
                if (
                    item["page"] == 1
                    and not c.get("bili_credential")
                    and whale
                    and whale.activated
                    and hasattr(whale.star_cls, "_ensure_api")
                ):
                    api = await whale.star_cls._ensure_api()
                with measure(arch.folder / key, c):
                    await arch.read(api, item["bv"], state)
                if state.get("status") != "ready":
                    raise ValueError("incomplete")
                item.update(status="done", retry=0)
                self.arc.signal.set()
                item.pop("error", None)
            except BudgetWait:
                item.update(
                    status="waiting", retry=0, attempts=max(0, item["attempts"] - 1)
                )
                item.pop("error", None)
            except Exception as exc:
                status = (
                    "held"
                    if item["attempts"] > max(0, int(c["bili_retry"]))
                    else "deferred"
                )
                item.update(
                    status=status,
                    error=type(exc).__name__,
                    retry=time.time() + max(10, int(c["bili_retry_gap"])),
                )
                logger.warning("视频处理暂未完成 %s %s", key, type(exc).__name__)
            dump(self.file, self.state)
            return
        if tag(self.state) != before:
            dump(self.file, self.state)

    async def loop(self):
        await asyncio.sleep(10)
        while self.plugin.config.get("bili_learning_enabled"):
            try:
                await self.tick()
                self.problem = ""
            except Exception as e:
                self.problem = (
                    str(e) if str(e) in ("disk", "FFmpeg") else type(e).__name__
                )
                logger.warning("视频队列暂缓 (%s)", self.problem)
            try:
                await asyncio.wait_for(
                    self.wake.wait(),
                    bound(self.plugin.config["bili_queue_seconds"], 600, 10),
                )
            except TimeoutError:
                pass
            self.wake.clear()

    def enqueue(self):
        from .course_archive import clip_source
        from .video_store import archives, owner_dir

        if self.reason():
            return
        root = owner_dir(self.plugin.catalog.directory, self.bound)
        state = self.arc._read(self.arc.learning_path)
        known = {
            j.get("fingerprint")
            for j in state.values()
            if j.get("video_owner") == self.bound
        }
        changed = False
        for key, folder, entry in archives(self.plugin.catalog.directory, self.bound):
            if folder.parent != root or entry.get("verified"):
                continue
            for x in load(folder / "candidates.json"):
                url = x["url"]
                if url in state and state[url].get("video_owner") != self.bound:
                    url += "&scope=" + self.bound[8:20]
                if url in state:
                    continue
                base = dict(
                    platform="bili",
                    fingerprint=x["fingerprint"],
                    targets=x["targets"],
                    video_key=key,
                    video_owner=self.bound,
                    origin=x["kind"],
                    groups={self.bound: {}},
                    permalink=x["url"],
                )
                if x["fingerprint"] in known or not set(x["targets"]) & {
                    "retort",
                    "expression",
                    "persona",
                    "initiate",
                    "multi_turn",
                }:
                    state[url] = dict(base, status="archive", topic=x["topic"])
                else:
                    state[url] = dict(base, source=clip_source(x))
                known.add(x["fingerprint"])
                changed = True
        if changed:
            self.arc._write(self.arc.learning_path, state)

    def valid(self, url, job):
        from .video_store import owner_dir

        key = job.get("video_key", "")
        if (
            self.reason()
            or job.get("video_owner") != self.bound
            or not re.fullmatch(r"BV[0-9A-Za-z]{10}(?:-p[0-9]+)?", key)
        ):
            return False
        folder = owner_dir(self.plugin.catalog.directory, self.bound) / key
        return any(
            x["url"] == job["permalink"]
            and x["fingerprint"] == job.get("fingerprint")
            and x["targets"] == job.get("targets")
            for x in load(folder / "candidates.json")
        )

    async def snapshot(self, url, job, groups):
        return "bili-v4-" + tag([url, job["sample"]])[:24]

    async def finish(self):
        from .course_media import finish_media
        from .video_store import archives, owner_dir

        if not self.bind() or self.busy or self.paused():
            return
        root = owner_dir(self.plugin.catalog.directory, self.bound)
        ready = [
            (k, f, e)
            for k, f, e in archives(self.plugin.catalog.directory, self.bound)
            if f.parent == root and not e.get("verified")
        ]
        if not ready:
            return
        self.busy = True
        try:
            live = self.arc._read(self.arc.learning_path)
            jobs = {
                j["permalink"]: j
                for j in live.values()
                if j.get("video_owner") == self.bound and j.get("permalink")
            }
            for k, f, e in ready:
                clips = load(f / "candidates.json")
                if any(
                    not jobs.get(x["url"], {}).get("status")
                    or jobs[x["url"]]["status"] == "retry_exhausted"
                    for x in clips
                ):
                    continue
                if not self.plugin.recall.video_ready(e["bv"], e["page"]):
                    continue
                e["queued"] = True
                size = await asyncio.to_thread(
                    finish_media,
                    f,
                    e["bv"],
                    e,
                    jobs,
                    self.plugin.config["bili_cleanup"],
                )
                if size:
                    e.update(
                        verified=True,
                        released_bytes=size
                        if self.plugin.config["bili_cleanup"]
                        else 0,
                    )
                    index = load(root / "index.json")
                    index[k] = e
                    dump(root / "index.json", index)
                    self.wake.set()
        finally:
            self.busy = False
