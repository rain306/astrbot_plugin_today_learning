"""Same-persona, public-only exchange between chat, readers and publishers."""

import asyncio
import hashlib
import re
import time
from datetime import datetime, timedelta, timezone

from astrbot.api import logger

from .bili_course import dump, load
from .clip_library import SERIOUS
from .public_voice import file_for, owner, scope
from .qq_feedback import METHODS, PRIVATE

DAY = 86400
ZONE = timezone(timedelta(hours=8))


def tag(value):
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def pairs(text):
    return {
        word[i : i + 2]
        for word in re.findall(r"[\w]+", text.lower())
        for i in range(len(word) - 1)
    }


def clean(raw):
    raw = " ".join(str(raw or "").split())
    return (
        ""
        if PRIVATE.search(raw)
        or re.search(r"https?://|[<>]|[Aa]uthorization|[Cc]ookie", raw)
        else raw[:220]
    )


def engine(plugin):
    slot = plugin.context.get_registered_star("astrbot_plugin_livingmemory")
    if slot and slot.activated:
        obj = slot.star_cls
        return getattr(
            getattr(obj, "initializer", None), "memory_engine", None
        ) or getattr(obj, "memory_engine", None)


class PublicExchange:
    def __init__(self, plugin):
        self.p = plugin
        self.lock = asyncio.Lock()
        self.sampler = None
        self._public_terms = (None, ())

    async def valid(self, name):
        if not name or name != owner(self.p.config):
            return False
        if getattr(self.p, "follow_default", False):
            default = await self.p.context.persona_manager.get_default_persona_v3()
            return name == default["name"]
        return True

    def path(self):
        return (
            self.p.catalog.directory
            / "public-events"
            / (scope(self.p.config)[8:] + ".json")
        )

    async def event(self, persona, event):
        if not self.p.config.get("share_activity", True) or not await self.valid(
            persona
        ):
            return False
        kind = event.get("kind")
        tid, pid = str(event.get("tid", "")), str(event.get("pid", ""))
        if (
            event.get("status") != "verified"
            or kind not in ("ordinary", "topic", "followup", "feedback")
            or not all(re.fullmatch("[1-9][0-9]{0,19}", x) for x in (tid, pid))
        ):
            return False
        now = time.time()
        stamp = float(event.get("at", now))
        if not now - 30 * DAY <= stamp <= now + 30:
            return False
        key = tag(
            ("reaction" if kind == "feedback" else "publication") + tid + "/" + pid
        )
        row = dict(at=stamp, kind=kind, tid=tid, pid=pid)
        if kind == "feedback":
            if not self.p.config.get("share_feedback", True) or event.get(
                "signal"
            ) not in ("short", "repeat", "natural"):
                return False
            row["signal"] = event["signal"]
        else:
            row.update(
                title=clean(event.get("title"))[:70], body=clean(event.get("body"))
            )
            if not row["body"]:
                return False
        async with self.lock:
            data = load(self.path()) or {}
            if key in data:
                return False
            data[key] = row
            data = {
                k: v
                for k, v in sorted(data.items(), key=lambda x: x[1]["at"])[-300:]
                if v["at"] > now - 30 * DAY
            }
            if key not in data:
                return False
            dump(self.path(), data)
        if kind != "feedback" and self.p.config.get("enable_memory"):
            try:
                lm = engine(self.p)
                if lm:
                    sid = scope(self.p.config)
                    await asyncio.wait_for(
                        lm.add_memory(
                            self.describe(row),
                            session_id=sid,
                            persona_id=persona,
                            importance=0.48,
                            metadata=dict(
                                source="public_tieba",
                                category="verified_public_activity",
                                activity_key=key,
                                public_scope=sid,
                                public_at=stamp,
                            ),
                        ),
                        3,
                    )
            except Exception as e:
                logger.warning(
                    "公开经历已保存在插件，记忆同步暂不可用 (%s)", type(e).__name__
                )
        return True

    @staticmethod
    def describe(row):
        when = datetime.fromtimestamp(row["at"], ZONE).strftime("%Y-%m-%d %H:%M")
        verb = "发帖" if row["kind"] == "topic" else "回复"
        return f"{when} 在贴吧{verb}《{row['title']}》：{row['body']}"

    def terms_for_voice(self):
        path = file_for(self.p)
        try:
            st = path.stat()
        except FileNotFoundError:
            return ()
        version = (str(path), st.st_ino, st.st_mtime_ns, st.st_size)
        previous, rows = self._public_terms
        if previous != version:
            items = []
            for url, entry in (load(path) or {}).items():
                sample = entry.get("sample", {})
                trick = clean(sample.get("technique"))
                if trick:
                    items.append(
                        (
                            url,
                            trick,
                            pairs(trick + " " + str(sample.get("situation", ""))),
                        )
                    )
            rows = tuple(items)
            self._public_terms = (version, rows)
        return rows

    def local(self, q, style, origin=""):
        now = time.time()
        p = self.p
        result = {}
        data = load(self.path()) if p.config.get("share_activity", True) else {}
        recent = [x for x in (data or {}).values() if now - x["at"] < 30 * DAY]
        terms = pairs(q)
        if style and p.config.get("share_feedback", True):
            tips = []
            for sig, tip in [
                ("short", "尽量简洁"),
                ("repeat", "避免重复同一个梗"),
                ("natural", "少用套话"),
            ]:
                if (
                    len(
                        {
                            x["tid"]
                            for x in recent
                            if x.get("signal") == sig and now - x["at"] < 7 * DAY
                        }
                    )
                    >= 2
                ):
                    tips.append(tip)
            scores = {}
            if (
                p.config.get("style_feedback_enabled")
                and p.config.get("feedback_aggregate")
                and p.config.get("feedback_persona_id") == owner(p.config)
            ):
                for group in p.zhihu_archive._learning_groups():
                    _, counts = p.feedback.advice(group)
                    for method, n in (counts or {}).items():
                        if method in METHODS:
                            scores[method] = scores.get(method, 0) + n
            tips.extend(
                k
                for k in sorted(scores, key=scores.get, reverse=True)[:2]
                if scores[k] >= 1.5
            )
            if tips:
                result["近期表达反馈"] = tips
        recall = bool(
            re.search(
                r"你.{0,10}(?:发帖|发过|回过|回了|说过|贴吧)|贴吧.{0,8}(?:发|回|说)", q
            )
        )
        date = next(
            (
                (datetime.now(ZONE) - timedelta(days=i)).date()
                for i, d in enumerate(("今天", "昨天", "前天"))
                if d in q
            ),
            None,
        )
        relevant = []
        for x in recent:
            if x["kind"] == "feedback" or (
                date and datetime.fromtimestamp(x["at"], ZONE).date() != date
            ):
                continue
            score = len(terms & pairs(x["title"] + " " + x["body"]))
            if recall or score >= 2:
                relevant.append((score, x["at"], self.describe(x)))
        if relevant:
            result["已回读确认的自身经历"] = [
                x[2] for x in sorted(relevant, reverse=True)[:2]
            ]
        if (
            style
            and p.config.get("recall_enabled", True)
            and p.config.get("zhihu_auto_adopt_style")
        ):
            hits = []
            for url, trick, keys in self.terms_for_voice() if len(terms) >= 2 else ():
                rank = len(terms & keys)
                if trick and rank >= 2:
                    weight = p.weights.weight(origin, url)
                    if weight:
                        hits.append((rank * weight, trick))
            if hits:
                result["接梗思路"] = max(hits)[1]
        return result

    async def knowledge(self, q):
        names = self.p.config.get("public_knowledge_bases", [])
        if isinstance(names, str):
            names = [names]
        names = {v.strip() for v in names if isinstance(v, str) and v.strip()}
        if not names:
            if self.p._knowledge_base_id() == "@local":
                from .partners import retrieve

                return await asyncio.to_thread(
                    retrieve, self.p, scope(self.p.config), q, False, "knowledge"
                )
            return
        data = await self.p.context.kb_manager.retrieve(
            query=q, kb_names=sorted(names), top_k_fusion=5, top_m_final=2
        )
        for r in data["results"]:
            if (
                (r.get("kb_name") in names or r.get("kb_id") in names)
                and clean(r.get("content"))
                and pairs(q) & pairs(r["content"])
            ):
                return clean(r["content"])

    async def memory(self, q):
        p = self.p
        if not p.config.get("enable_memory") or not p.config.get(
            "share_activity", True
        ):
            return
        lm = engine(p)
        if not lm:
            return
        sid = scope(p.config)
        known = load(self.path()) or {}
        if not known:
            return
        # The final acceptance test requires two shared bigrams in the verified body.
        # A query with no possible match cannot benefit from a remote search.
        query_terms = pairs(q)
        if len(query_terms) < 2 or not any(
            x.get("kind") != "feedback"
            and time.time() - x["at"] < 30 * DAY
            and len(query_terms & pairs(x["body"])) >= 2
            for x in known.values()
        ):
            return
        for hit in await lm.search_memories(
            q, k=5, session_id=sid, persona_id=owner(p.config)
        ):
            meta = getattr(hit, "metadata", {}) or {}
            key = meta.get("activity_key")
            if (
                meta.get("category") == "verified_public_activity"
                and meta.get("public_scope") == sid
                and key in known
            ):
                row = known[key]
                if (
                    row["kind"] != "feedback"
                    and time.time() - row["at"] < 30 * DAY
                    and len(pairs(q) & pairs(row["body"])) >= 2
                ):
                    return self.describe(row)

    async def query(self, persona, text, origin="tieba", *, style_allowed=True):
        if not await self.valid(persona):
            return {}
        q = str(text or "").strip()[:220]
        if not q or PRIVATE.search(q) or re.search(r"https?://|[<>]", q):
            return {}
        cfg = self.p.config
        style = (
            style_allowed and not SERIOUS.search(q) and cfg.get("enable_style_learning")
        )
        result = await asyncio.to_thread(self.local, q, style, origin)
        jobs = {}
        if style and cfg.get("recall_enabled", True):
            jobs["引文"] = self.p.recall.reference(q, origin)
        if not SERIOUS.search(q) or re.search("知识库|资料库", q):
            jobs["公开知识"] = self.knowledge(q)
        if not result.get("已回读确认的自身经历") and not re.search(
            "今天|昨天|前天", q
        ):
            jobs["相关经历"] = self.memory(q)
        for key, v in zip(
            jobs,
            await asyncio.gather(
                *(asyncio.wait_for(v, 3.9) for v in jobs.values()),
                return_exceptions=True,
            ),
        ):
            if isinstance(v, str) and v:
                result[key] = v[:900]
        if result.get("引文"):
            result.pop("接梗思路", None)
        if (
            style
            and not result.get("公开知识")
            and not any(k in result for k in ("接梗思路", "引文", "相关经历"))
        ):
            from .partners import retrieve

            note = await asyncio.to_thread(retrieve, self.p, scope(cfg), q)
            if note:
                result["公开知识"] = result.get("公开知识") or note
        if style and cfg.get("style_clip_transfer_enabled", True):
            result["语气"] = cfg.get("style_clip_transfer_instructions", "")[:1400]
        return result if await self.valid(persona) else {}
