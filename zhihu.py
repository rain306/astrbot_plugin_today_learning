"""Scheduled ingestion of public results from the Zhihu developer search API."""

import asyncio
import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp
from astrbot.api import logger

from .catalog import _atomic_text
from .integrations import (
    ShareDocument,
    adopt_external_style,
    remember_external_style,
    style_group_origin,
    submit_external_style,
    validate_external_style,
)
from .public_voice import personality, publish, save_public_note, scope
from .queue_io import commit_inbox, finish_io, intake, read_pending
from .tieba_learning import DEFAULT_FORUMS, read_inbox
from .zhihu_learning import blind_style_test, distill_style, screen_style, source_sample

SEARCH_URL = "https://developer.zhihu.com/api/v1/content/zhihu_search"
STATUS_FILE = "zhihu_scan.json"
CONTENT_KIND = "知乎官方搜索摘要"
MAX_TOPICS = 10
QUERY_SPACING_SECONDS = 2
MAX_LEARNING_GROUPS = 8
MAX_LEARNING_PER_SCAN = 2
MAX_PENDING_LEARNING = 16
LEARNING_DAILY_DEFAULTS = {"zhihu": 4, "tieba": 3}
LEARNING_TIMEZONE = timezone(timedelta(hours=8))
LEARNING_RETRY_SECONDS = 600
MAX_LEARNING_ATTEMPTS = 6
RESULT_COUNT = 10
MAX_RESPONSE_BYTES = 2_000_000
HAN = re.compile(r"[\u3400-\u9fff]+")
WORD = re.compile(
    r"[\u3400-\u9fff]+|[a-z0-9][a-z0-9_+#-]*(?:\.[a-z0-9][a-z0-9_+#-]*)*", re.IGNORECASE
)
EMPHASIS_TAG = re.compile(r"</?(?:em|mark|b|strong)\b[^>]*>", re.IGNORECASE)
STYLE_TOPICS = {
    "人类迷惑发言": ("人类迷惑发言", "迷惑发言", "迷惑言论"),
    "雷霆发言": ("雷霆发言", "雷霆言论"),
    "梗": (
        "玩梗",
        "造梗",
        "烂梗",
        "热梗",
        "老梗",
        "网络梗",
        "搞笑梗",
        "这个梗",
        "什么梗",
        "梗图",
        "梗文化",
        "梗的",
        "梗吗",
        "梗？",
    ),
    "地狱笑话": ("地狱笑话", "地狱梗"),
    "神回复": ("神回复", "神评论", "高赞回复", "搞笑回复"),
    "刻薄抽象文案": ("刻薄抽象文案", "抽象文案", "刻薄文案", "阴阳怪气文案"),
}
STYLE_TOPICS["网络热梗"] = STYLE_TOPICS["梗"]
PUBLIC_PATHS = {
    "www.zhihu.com": re.compile(r"/question/[0-9]+(?:/answer/[0-9]+)?"),
    "zhihu.com": re.compile(r"/question/[0-9]+(?:/answer/[0-9]+)?"),
    "zhuanlan.zhihu.com": re.compile(r"/p/[0-9]+"),
}
ERRORS = {
    10001: "invalid_query",
    20001: "unauthorized",
    30001: "rate_limited",
    90001: "upstream_error",
}


class ZhihuError(Exception):
    """Non-sensitive status suitable for the local scan receipt."""


def public_url(value: str, *, attribution: bool = False) -> str:
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return ""
    path = parts.path.rstrip("/")
    pattern = PUBLIC_PATHS.get(host)
    if (
        parts.scheme != "https"
        or not pattern
        or not pattern.fullmatch(path)
        or port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
    ):
        return ""
    query = ""
    if attribution and len(parts.query) <= 2048 and parts.query.count("&") < 32:
        params = dict(parse_qsl(parts.query, max_num_fields=32))
        medium = params.get("utm_medium", "")
        source = params.get("utm_source", "")
        if medium == "openapi_platform" and re.fullmatch(
            r"[a-zA-Z0-9_-]{1,128}", source
        ):
            query = urlencode({"utm_medium": medium, "utm_source": source})
    return urlunsplit(
        ("https", "www.zhihu.com" if host == "zhihu.com" else host, path, query, "")
    )


def _text(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(EMPHASIS_TAG.sub("", unescape(value[:limit])).split())


def _topic_matches(topic: str, text: str) -> bool:
    if topic in STYLE_TOPICS:
        return any(alias in text for alias in STYLE_TOPICS[topic])
    words = set(WORD.findall(text.casefold()))
    original = WORD.findall(topic)
    terms = {term.casefold() for term in original}
    if not terms:
        return False
    has_han = any(HAN.fullmatch(term) for term in original)
    identifiers = {
        term.casefold()
        for term in original
        if not HAN.fullmatch(term)
        and (has_han or not term.isalpha() or any(c.isupper() for c in term[1:]))
    }
    if not identifiers.issubset(words):
        return False
    remaining = terms - identifiers
    han_text = " ".join(word for word in words if HAN.fullmatch(word))

    def matches(term: str) -> bool:
        if not HAN.fullmatch(term):
            return term in words
        if term in han_text:
            return True
        pairs = {term[index : index + 2] for index in range(len(term) - 1)}
        return len(pairs) >= 2 and sum(pair in han_text for pair in pairs) * 2 >= len(
            pairs
        )

    return sum(matches(term) for term in remaining) * 2 >= len(remaining)


def _candidate(item: dict, topic: str) -> ShareDocument | None:
    if not isinstance(item, dict) or not isinstance(item.get("Url"), str):
        return None
    url = public_url(item["Url"], attribution=True)
    title = _text(item.get("Title"), 300)
    excerpt = _text(item.get("ContentText"), 12_000)
    min_body_length = 20 if topic in STYLE_TOPICS else 60
    if (
        not url
        or not title
        or sum(char.isalnum() for char in excerpt) < min_body_length
    ):
        return None
    if not _topic_matches(topic, f"{title} {excerpt}"):
        return None
    return ShareDocument(
        url=url,
        platform="知乎",
        title=title,
        author=_text(item.get("AuthorName"), 120),
        text=f"以下内容为知乎搜索提供的摘要。\n\n{excerpt}",
        pictures=tuple(
            (v.get("Url") or v.get("url") or "") if isinstance(v, dict) else v
            for v in (item.get("Images") or item.get("ImageUrls") or [])[:6]
            if isinstance(v, (dict, str))
        ),
        content_kind=CONTENT_KIND,
        topic=topic,
    )


async def search(session, secret: str, topic: str, *, recent: bool) -> list:
    parameters = {"Query": topic, "Count": str(RESULT_COUNT)}
    if recent:
        parameters["SortBy"] = "EditTime:desc"
    headers = {
        "Authorization": f"Bearer {secret}",
        "X-Request-Timestamp": str(int(time.time())),
        "Content-Type": "application/json",
    }
    try:
        async with session.get(
            SEARCH_URL, params=parameters, headers=headers, allow_redirects=False
        ) as response:
            if response.status in (401, 403):
                raise ZhihuError("unauthorized")
            if response.status == 429:
                raise ZhihuError("rate_limited")
            if response.status != 200:
                raise ZhihuError("upstream_error")
            raw = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                raw.extend(chunk)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ZhihuError("invalid_response")
        payload = json.loads(raw)
    except TimeoutError:
        raise ZhihuError("timeout") from None
    except aiohttp.ClientError:
        raise ZhihuError("network_error") from None
    except ValueError:
        raise ZhihuError("invalid_response") from None
    if not isinstance(payload, dict):
        raise ZhihuError("invalid_response")
    code = payload.get("Code")
    if type(code) is not int:
        raise ZhihuError("invalid_response")
    if code != 0:
        raise ZhihuError(ERRORS.get(code, "upstream_error"))
    data = payload.get("Data")
    items = data.get("Items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ZhihuError("invalid_response")
    return items[:RESULT_COUNT]


def _setting(value, default: int, minimum: int, maximum: int) -> int:
    try:
        return min(maximum, max(minimum, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _timestamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


class ZhihuArchive:
    def __init__(self, plugin):
        self.plugin = plugin
        directory = Path(plugin.catalog.directory)
        self.status_path = directory / STATUS_FILE
        self.seen_path = directory / "zhihu_imported.json"
        self.learning_path = directory / "zhihu_learning.json"
        self.tieba_inbox = directory / "tieba-style-inbox"
        self.style_defaults = plugin.learning_defaults
        self.task: asyncio.Task | None = None
        self.signal = asyncio.Event()
        self.reviewing = False
        self._idle_stamp = None

    def start(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._loop())

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    @staticmethod
    def _read(path: Path) -> dict:
        try:
            with path.open(encoding="utf-8") as handle:
                state = json.load(handle)
        except FileNotFoundError:
            return {}
        if not isinstance(state, dict):
            raise ValueError("invalid local state")
        return state

    @staticmethod
    def _write(path: Path, state: dict):
        _atomic_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")

    async def poll_once(self):
        config = self.plugin.config
        current = time.time()
        previous = await asyncio.to_thread(self._read, self.status_path)
        before = {**previous, "status": "disabled"}
        configured_topics = config.get("zhihu_topics")
        normalized = (
            {
                " ".join(topic.split()).casefold(): " ".join(topic.split())
                for topic in configured_topics
                if isinstance(topic, str)
                and 0 < len(topic.strip()) <= 120
                and WORD.search(topic)
            }
            if isinstance(configured_topics, list)
            else {}
        )
        topics = list(normalized.values())[:MAX_TOPICS]
        topic_signature = hashlib.sha256(
            json.dumps(
                list(normalized)[:MAX_TOPICS],
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        kb_id = self.plugin._knowledge_base_id()
        if config.get("zhihu_enabled"):
            if not topics:
                before["status"] = "missing_topics"
            elif not kb_id:
                before["status"] = "missing_knowledge_base"
            else:
                try:
                    from .access import credential

                    try:
                        secret = await asyncio.to_thread(
                            credential, config, "zhihu", self.plugin.catalog.directory
                        )
                    except (ValueError, OSError):
                        raise ZhihuError("unreadable_credentials") from None
                    if (
                        not secret
                        or len(secret) > 4096
                        or not all(33 <= ord(c) <= 126 for c in secret)
                    ):
                        raise ZhihuError("invalid_credentials")
                except ZhihuError as error:
                    before["status"] = str(error)
                else:
                    interval = (
                        _setting(config.get("zhihu_interval_hours"), 12, 1, 168) * 3600
                    )
                    if (
                        topic_signature != previous.get("topic_signature")
                        or current >= previous.get("last_attempt_unix", 0) + interval
                    ):
                        await self._scan(
                            secret,
                            topics,
                            kb_id,
                            current,
                            interval,
                            previous,
                            topic_signature,
                        )
                    elif previous.get("status") in {
                        "disabled",
                        "missing_topics",
                        "missing_knowledge_base",
                        "missing_credentials",
                        "unreadable_credentials",
                        "invalid_credentials",
                    }:
                        await finish_io(self._write, self.status_path, {**previous, "status": "waiting"})
                    return
        if before != previous:
            await finish_io(self._write, self.status_path, before)

    async def _scan(
        self, secret, topics, kb_id, current, interval, previous, topic_signature
    ):
        config = self.plugin.config
        limit = _setting(config.get("zhihu_max_items"), 3, 1, 10)
        query_limit = _setting(config.get("zhihu_queries_per_scan"), 4, 1, MAX_TOPICS)
        sequence = previous.get("scan_number", 0)
        recent = bool(sequence % 2)
        seen = await asyncio.to_thread(self._read, self.seen_path)
        topic_count = len(topics)
        offset = 0
        if previous.get("topic_signature") == topic_signature:
            offset = (
                previous.get("next_topic_index", sequence * query_limit) % topic_count
            )
        scheduled_topics = (topics[offset:] + topics[:offset])[:query_limit]
        status = {
            "status": "running",
            "last_attempt_unix": current,
            "last_attempt_at": _timestamp(current),
            "next_scan_at": _timestamp(current + interval),
            "scan_number": sequence + 1,
            "topic_signature": topic_signature,
            "sort": "updated" if recent else "relevance",
            "topics_configured": topic_count,
            "topics_scheduled": len(scheduled_topics),
            "next_topic_index": offset,
            "requests": 0,
            "results": 0,
            "filtered": 0,
            "duplicates": 0,
            "imported": 0,
            "import_failed": 0,
            "learning_queued": 0,
            "sources": [],
        }
        await finish_io(self._write, self.status_path, status)
        candidates = []
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
            for index, topic in enumerate(scheduled_topics):
                if index:
                    await asyncio.sleep(QUERY_SPACING_SECONDS)
                status["requests"] += 1
                try:
                    items = await search(session, secret, topic, recent=recent)
                except ZhihuError as error:
                    status["status"] = str(error)
                    break
                status["next_topic_index"] = (
                    status["next_topic_index"] + 1
                ) % topic_count
                status["results"] += len(items)
                topic_results = []
                for item in items:
                    document = _candidate(item, topic)
                    if document is None:
                        status["filtered"] += 1
                    else:
                        topic_results.append(document)
                candidates.append(topic_results)
                await finish_io(self._write, self.status_path, status)

        for rank in range(RESULT_COUNT):
            for results in candidates:
                if rank >= len(results):
                    continue
                document = results[rank]
                canonical = public_url(document.url)
                key = hashlib.sha256(f"{kb_id}\0{canonical}".encode()).hexdigest()
                if key in seen:
                    status["duplicates"] += 1
                    continue
                _, imported = await self.plugin._persist_document(document, kb_id)
                if not imported:
                    status["import_failed"] += 1
                    if status["import_failed"] >= limit:
                        break
                    continue
                if status["learning_queued"] < MAX_LEARNING_PER_SCAN:
                    try:
                        from .vision import observe

                        visual = await observe(
                            self.plugin, "zhihu", canonical, document.pictures
                        )
                        status["learning_queued"] += await self._queue_learning(
                            document, canonical, visual
                        )
                    except (OSError, ValueError) as error:
                        logger.warning(
                            f"表达学习记录暂时无法保存 ({type(error).__name__})"
                        )
                seen[key] = True
                await finish_io(self._write, self.seen_path, seen)
                status["imported"] += 1
                status["sources"].append(canonical)
                if status["imported"] >= limit:
                    break
            if max(status["imported"], status["import_failed"]) >= limit:
                break
        if status["status"] == "running":
            status["status"] = (
                "import_failed" if status["import_failed"] else "completed"
            )
        status["finished_at"] = _timestamp(time.time())
        await finish_io(self._write, self.status_path, status)

    def public_targets(self):
        name = scope(self.plugin.config)
        if name:
            personality(self.plugin.context, self.plugin.config)
        return [name] if name else []

    def _learning_groups(self) -> list[str]:
        groups = self.plugin.config.get("zhihu_learning_groups")
        if not isinstance(groups, list):
            return []
        return list(
            dict.fromkeys(
                str(group).strip()
                for group in groups
                if re.fullmatch(r"[0-9]{5,20}", str(group).strip())
            )
        )[:MAX_LEARNING_GROUPS]

    async def _queue_learning(
        self, document: ShareDocument, canonical: str, visual=""
    ) -> bool:
        groups = self.public_targets()
        if (
            not groups
            or not self._learning_channels()
            or not self._daily_learning_limit("zhihu")
        ):
            return False
        source = source_sample(document)
        if source is None:
            return False
        # The dashboard uses reviewing to defer concurrent retry writes.
        self.reviewing = True
        try:
            return await finish_io(self._append_document, canonical, source, visual, groups)
        finally:
            self.reviewing = False

    def _append_document(self, canonical, source, visual, groups):
        state = self._read(self.learning_path)
        if canonical in state or self._learning_capacity(state, "zhihu") <= 0:
            return False
        if visual:
            source["visual"] = visual[:200]
        state[canonical] = {"source": source, "groups": {group: {} for group in groups}}
        self._write(self.learning_path, state)
        return True

    @staticmethod
    def _learning_capacity(state, platform):
        return MAX_PENDING_LEARNING - sum(
            "source" in job
            and job.get("platform", "zhihu") == platform
            and (platform != "bili" or job.get("video_key"))
            for job in state.values()
        )

    def _daily_learning_limit(self, platform):
        if platform == "bili":
            return max(0, int(self.plugin.config.get("bili_learning_daily_limit", 0)))
        return _setting(
            self.plugin.config.get(f"{platform}_learning_daily_limit"),
            LEARNING_DAILY_DEFAULTS[platform],
            0,
            24,
        )

    def learning_platforms(self):
        config = self.plugin.config
        return tuple(
            platform
            for platform, enabled in (
                ("zhihu", config.get("zhihu_enabled")),
                ("bili", config.get("bili_learning_enabled")),
                ("tieba", config.get("tieba_learning_enabled", True)),
            )
            if enabled
        )

    async def _queue_tieba_learning(self):
        groups = self.public_targets()
        if (
            "tieba" not in self.learning_platforms()
            or not groups
            or not self._learning_channels()
            or not self._daily_learning_limit("tieba")
        ):
            return
        from .recall import remember_tieba

        forums = self.plugin.config.get("tieba_learning_forums", DEFAULT_FORUMS)
        if not isinstance(forums, (list, tuple)):
            return
        started = time.monotonic()
        rows = await finish_io(
            intake, self.tieba_inbox, tuple(forums), read_inbox, remember_tieba
        )
        elapsed = time.monotonic() - started
        if elapsed >= 2:
            logger.warning("贴吧学习收件箱等待 %.2fs（含调度时间）", elapsed)
        if not rows or groups != self.public_targets():
            return
        state = await asyncio.to_thread(self._read, self.learning_path)
        capacity = self._learning_capacity(state, "tieba")
        retired = []
        added = 0
        for path, url, source in rows:
            if source is not None and url not in state:
                if added >= min(capacity, MAX_LEARNING_PER_SCAN):
                    continue
                state[url] = {
                    "platform": "tieba",
                    "source": source,
                    "groups": {group: {} for group in groups},
                }
                added += 1
            retired.append(path)
        if retired:
            await finish_io(commit_inbox, self._write, self.learning_path,
                            state if added else None, retired)

    def _learning_channels(self):
        channels = []
        if self.plugin.config.get("enable_style_learning"):
            channels.append("review_id")
            if self.plugin.config.get("zhihu_auto_adopt_style") is True:
                channels.append("style_adoption")
        if self.plugin.config.get("enable_memory"):
            channels.append("memory_id")
        return channels

    async def _learn_pending(self):
        await self.plugin._defaults()
        groups = self.public_targets()
        channels = self._learning_channels()
        platforms = self.learning_platforms()
        if not platforms or not groups or not channels:
            return
        if "bili" in platforms:
            try:
                self.plugin.course.enqueue()
                await self.plugin.course.finish()
            except Exception as e:
                logger.warning("视频归档检查暂停 (%s)", type(e).__name__)
        started = time.monotonic()
        self._idle_stamp, state = await asyncio.to_thread(
            read_pending, self.learning_path, self._read, self._idle_stamp
        )
        elapsed = time.monotonic() - started
        if elapsed >= 2:
            logger.warning("学习队列检查等待 %.2fs（含调度时间）", elapsed)
        if state is None:
            return

        current = time.time()
        today = datetime.fromtimestamp(current, LEARNING_TIMEZONE).date().isoformat()
        limit = {
            platform: self._daily_learning_limit(platform) for platform in platforms
        }
        used = dict.fromkeys(platforms, 0)
        for job in state.values():
            platform = job.get("platform", "zhihu")
            if platform in used and job.get("learning_day") == today:
                used[platform] += 1
        selected = 0
        # Drain the older text queues too when a video adds hundreds of clips.
        pending = [(u, j) for u, j in state.items() if "source" in j]
        pending.sort(
            key=lambda pair: (
                pair[1].get("platform") == "bili",
                bool(pair[1].get("format_recheck")),
            )
        )
        for url, job in pending:
            platform = job.get("platform", "zhihu")
            if (
                platform not in limit
                or (platform != "bili" and not limit[platform])
                or current < job.get("retry_at", 0)
            ):
                continue
            targets = {
                group: progress
                for group, progress in job["groups"].items()
                if group in groups
            }
            if not targets and not any(g.startswith("persona:") for g in job["groups"]):
                # Pending public samples written before persona scoping, without any private material.
                if not any(job["groups"].values()):
                    job["groups"] = targets = {g: {} for g in groups}
            if not targets or scope(self.plugin.config) not in targets:
                continue
            from .integrations import standalone

            if (
                "style_adoption" in channels
                and standalone(self.plugin.context)
                and any(
                    v.get("review_id")
                    and not str(v["review_id"]).startswith("local-")
                    and "style_adoption" not in v
                    for v in targets.values()
                )
            ):
                continue
            use_channels = channels
            if platform == "bili":
                if (
                    not job.get("video_key")
                    or not self.plugin.course.valid(url, job)
                    or "style_adoption" not in channels
                ):
                    continue
                if not set(job["targets"]) & {
                    "expression",
                    "multi_turn",
                    "retort",
                    "initiate",
                    "persona",
                }:
                    use_channels = [c for c in channels if c == "memory_id"]
                    if not use_channels:
                        self._finish_learning(url, state, "archive")
                        continue
            if all(
                all(field in progress for field in use_channels)
                for progress in targets.values()
            ):
                self._finish_learning(url, state)
                continue
            attempts = job.get("attempts", 0)
            if platform == "bili" and job.get("held"):
                continue
            if platform == "bili" and attempts >= 1 + max(
                0, int(self.plugin.config["bili_retry"])
            ):
                job["held"] = True
                self._write(self.learning_path, state)
                continue
            if platform != "bili" and attempts >= MAX_LEARNING_ATTEMPTS:
                self._finish_learning(url, state, "retry_exhausted")
                continue
            if selected >= MAX_LEARNING_PER_SCAN:
                break
            if job.get("learning_day") != today:
                if limit[platform] and used[platform] >= limit[platform]:
                    continue
                job["learning_day"] = today
                used[platform] += 1
            selected += 1
            from .spending import BudgetWait

            job["attempts"] = attempts + 1
            job["retry_at"] = current + LEARNING_RETRY_SECONDS
            self._write(self.learning_path, state)
            try:
                if platform == "bili":
                    from .video_store import measure, owner_dir

                    folder = (
                        owner_dir(self.plugin.catalog.directory, job["video_owner"])
                        / job["video_key"]
                    )
                    with measure(folder, self.plugin.config):
                        async with asyncio.timeout(
                            max(
                                900, 32 * int(self.plugin.config["bili_review_timeout"])
                            )
                        ):
                            await self._learn_source(
                                url, job, targets, use_channels, state
                            )
                    if "source" in state[url]:
                        job["retry_at"] = time.time() + max(
                            10, int(self.plugin.config["bili_retry_gap"])
                        )
                        self._write(self.learning_path, state)
                else:
                    async with asyncio.timeout(480):
                        await self._learn_source(url, job, targets, use_channels, state)
            except BudgetWait:
                job["attempts"] = attempts
                job.pop("retry_at", None)
                self._write(self.learning_path, state)
                break
            except Exception as error:
                if platform == "bili":
                    job["retry_at"] = time.time() + max(
                        10, int(self.plugin.config["bili_retry_gap"])
                    )
                    if (
                        isinstance(error, ValueError)
                        and str(error) == "invalid model JSON"
                    ):
                        job["format_recheck"] = True
                    job["error"] = type(error).__name__
                    self._write(self.learning_path, state)
                logger.warning(f"表达学习暂未完成 ({type(error).__name__})")
            finally:
                if (
                    platform == "bili"
                    and limit[platform]
                    and self.plugin.config.get("bili_wide_screen")
                ):
                    used[platform] = sum(
                        j.get("platform") == "bili" and j.get("learning_day") == today
                        for j in state.values()
                    )

    def _finish_learning(self, url, state, status="processed"):
        job = state[url]
        finished = {
            "status": status,
            "topic": job["source"]["topic"],
            "groups": job["groups"],
        }
        if "screening" in job:
            finished["screening"] = {
                key: job["screening"][key] for key in ("axis", "reason")
            }
            if job.get("platform") == "bili":
                if "filter_reason" in job:
                    finished["filter_reason"] = job["filter_reason"]
                for k in ("lines", "kind"):
                    if k in job["screening"]:
                        finished["screening"][k] = job["screening"][k]
        if job.get("platform") == "bili":
            for key in (
                "wide_meta",
                "evaluation",
                "sample",
                "filter_reason",
                "providers",
                "transfer_check",
                "model_roles",
                "derivation",
                "control_review",
                "creative_attempted",
                "video_key",
                "video_owner",
                "origin",
                "permalink",
                "previous_assessment",
                "attempts",
            ):
                if key in job:
                    finished[key] = job[key]
            if job.get("wide_meta") and finished.get("model_roles"):
                info = job["wide_meta"]
                finished["model_roles"] = {
                    **finished["model_roles"],
                    "screen": {"model": info["model"], "effort": info["effort"]},
                }
                finished["providers"] = [
                    info["model"],
                    *finished.get("providers", [])[1:],
                ]
        for field in (
            "platform",
            "blind_passed",
            "blind_counts",
            "learning_day",
            "fingerprint",
            "targets",
            "version",
        ):
            if field in job:
                finished[field] = job[field]
        from .semantic_gate import note_finished

        if job.get("dedup"):
            finished["dedup"] = job["dedup"]
            from .semantic_gate import angle

            finished["dedup_source"] = angle(job["source"])[:340]
            if job.get("sample"):
                finished["sample"] = job["sample"]
        note_finished(self.plugin, url, finished, job["source"])
        state[url] = finished
        self._write(self.learning_path, state)

    async def _learning_provider(self, key, targets, platform_id):
        from .learning_config import choose

        return choose(self.plugin.config, key)

    async def _learn_source(self, url, job, targets, channels, state):
        context = self.plugin.context
        config = self.plugin.config
        platform = job.get("platform", "zhihu")
        platform_id = str(
            self.plugin.config.get("zhihu_learning_platform_id") or ""
        ).strip()
        source = job["source"]
        from .semantic_gate import gate

        deduper = gate(self.plugin)
        if await deduper.pre(self, url, job, state):
            self._finish_learning(url, state, "duplicate_source")
            return

        from .learning_config import choose, instructions

        def guidance(key):
            return instructions(context, config, key)

        if platform == "bili":
            from .bili_transfer import transfer
            from .wide_screen import prepare

            await prepare(self, job, state)
            providers = {
                role: choose(config, "bili_" + role + "_provider")
                for role in (
                    "screen",
                    "distill",
                    "example",
                    "exam",
                    "reply",
                    "judge",
                    "verify",
                    "creative",
                    "retest",
                )
            }
            tasks = [
                t
                for t in (config.get("style_blind_tasks") or [])
                if isinstance(t, str)
                and t.strip()
                and t.strip() != guidance("style_bili_control").strip()
            ]
            status = await transfer(
                context,
                job,
                providers,
                guidance,
                tasks or self.style_defaults["style_blind_tasks"],
                _setting(config.get("style_blind_min_wins"), 2, 1, 3),
                lambda: self._write(self.learning_path, state),
                validate_external_style,
                config,
            )
            if status:
                self._finish_learning(url, state, status)
                return
            sample = job["sample"]
            gated = {"style_adoption", "memory_id"}
        else:
            if "screening" not in job:
                provider = await self._learning_provider(
                    "style_screen_provider_id", targets, platform_id
                )
                job["screening"] = await screen_style(
                    context,
                    provider,
                    source,
                    instructions=guidance("style_screen_instructions"),
                )
                self._write(self.learning_path, state)
            if job["screening"]["axis"] == "reject":
                self._finish_learning(url, state, "screen_rejected")
                return
            if "sample" not in job:
                provider = await self._learning_provider(
                    "zhihu_learning_provider_id", targets, platform_id
                )
                sample = await distill_style(
                    context,
                    provider,
                    source,
                    instructions=guidance("style_distill_instructions"),
                    screening=job["screening"],
                    example_provider=choose(config, "style_example_provider"),
                    example_prompt=guidance("style_example_instructions"),
                )
                if sample is not None:
                    try:
                        validate_external_style(context, sample)
                    except ValueError:
                        sample = None
                job["sample"] = sample
                self._write(self.learning_path, state)
            sample = job["sample"]
            if sample is None:
                self._finish_learning(url, state, "filtered")
                return
            gated = {"style_adoption", "memory_id"}
            if "blind_passed" not in job:
                reply_provider = await self._learning_provider(
                    "style_blind_reply_provider_id", targets, platform_id
                )
                judge_provider = await self._learning_provider(
                    "style_blind_test_provider_id", targets, platform_id
                )
                from .partners import choose_questions

                tasks = choose_questions(config, self.style_defaults, url)
                minimum_wins = _setting(
                    config.get("style_blind_min_wins"), 2, 1, len(tasks)
                )
                outcome = await blind_style_test(
                    context,
                    reply_provider,
                    judge_provider,
                    sample,
                    tasks=tasks,
                    minimum_wins=minimum_wins,
                    reply_instructions=guidance("style_blind_reply_instructions"),
                    judge_instructions=guidance("style_blind_judge_instructions"),
                )
                job["blind_passed"] = outcome.pop("passed")
                job["blind_counts"] = outcome
                self._write(self.learning_path, state)
            if job["blind_passed"] is not True:
                self._finish_learning(url, state, "blind_rejected")
                return
        if scope(config) not in targets:
            return
        # Serialize the final check with publication, including concurrent supplement workers.
        async with deduper.adopt:
            if scope(config) not in targets:
                return
            if await deduper.post(url, job):
                self._finish_learning(url, state, "duplicate_method")
                return
            await self._publish_checked(url, job, targets, channels, state, gated)

    async def _publish_checked(self, url, job, targets, channels, state, gated):
        context, config = self.plugin.context, self.plugin.config
        platform = job.get("platform", "zhihu")
        platform_id = str(config.get("zhihu_learning_platform_id") or "").strip()
        from .voice_examples import reviewed
        source, sample = job["source"], reviewed(job)
        if sample is None:
            self._finish_learning(url, state, "transfer_rejected")
            return
        if platform == "bili" and "version" not in job:
            job["version"] = await self.plugin.course.snapshot(url, job, targets)
            self._write(self.learning_path, state)
        if "review_id" in channels:
            for group, progress in targets.items():
                from .integrations import standalone

                if "review_id" in progress:
                    if (
                        "style_adoption" in progress
                        or not str(progress["review_id"]).startswith("local-")
                        or standalone(context)
                    ):
                        continue
                try:
                    progress["review_id"] = await submit_external_style(
                        context,
                        group,
                        platform,
                        source["topic"],
                        url,
                        sample,
                    )
                    self._write(self.learning_path, state)
                except Exception as error:
                    logger.warning(f"外部表达审查提交暂未完成 ({type(error).__name__})")
        for group, progress in targets.items():
            for field in channels:
                if scope(config) != group:
                    return
                if (
                    field == "memory_id"
                    and "style_adoption" in channels
                    and progress.get("style_adoption") != "approved"
                ):
                    if progress.get("style_adoption") == "skipped":
                        progress["memory_id"] = "skipped"
                    continue
                if field not in gated or field in progress:
                    continue
                if field == "style_adoption" and "review_id" in progress:
                    from .integrations import standalone

                    if str(progress["review_id"]).startswith("local-") != standalone(
                        context
                    ):
                        continue
                if field == "style_adoption" and "review_id" not in progress:
                    continue
                try:
                    if field == "style_adoption":
                        record_id = await adopt_external_style(
                            context,
                            progress["review_id"],
                            group,
                            platform,
                            source["topic"],
                            url,
                            sample,
                            blind_passed=job.get("blind_passed"),
                        )
                    elif group == scope(self.plugin.config):
                        record_id = await save_public_note(self.plugin, job, url)
                    else:
                        origin = style_group_origin(context, group, platform_id)
                        record_id = await remember_external_style(
                            context,
                            group,
                            origin,
                            platform,
                            source["topic"],
                            url,
                            {
                                **sample,
                                "insight": source.get("insight", ""),
                                "targets": source.get("targets", []),
                            },
                            blind_passed=job.get("blind_passed"),
                        )
                    progress[field] = record_id
                    if field in ("memory_id", "style_adoption") and group == scope(config):
                        from .style_retirement import link
                        from .integrations import _style_source
                        link(self.plugin, group, progress, _style_source(platform, source["topic"], url))
                    if field == "style_adoption" and record_id == "approved":
                        publish(self.plugin, url, job)
                    self._write(self.learning_path, state)
                except Exception as error:
                    logger.warning(f"外部表达写入暂未完成 ({type(error).__name__})")
        if all(
            all(field in progress for field in channels)
            for progress in targets.values()
        ):
            status = (
                "blind_rejected" if job.get("blind_passed") is False else "processed"
            )
            self._finish_learning(url, state, status)

    async def _loop(self):
        while True:
            try:
                await self.plugin._defaults()
                await self.poll_once()
            except Exception as error:
                logger.warning(
                    f"知乎自动收录遇到配置或本地状态错误 ({type(error).__name__})"
                )
            self.reviewing = True
            try:
                try:
                    await self._queue_tieba_learning()
                except Exception as error:
                    logger.warning(f"贴吧表达素材读取暂未完成 ({type(error).__name__})")
                try:
                    await self._learn_pending()
                except Exception as error:
                    logger.warning(
                        f"今日多平台学习遇到配置或本地状态错误 ({type(error).__name__})"
                    )
            finally:
                self.reviewing = False
            try:
                await asyncio.wait_for(
                    self.signal.wait(),
                    max(10, min(600, int(self.plugin.config["learning_poll_seconds"]))),
                )
            except TimeoutError:
                pass
            self.signal.clear()
