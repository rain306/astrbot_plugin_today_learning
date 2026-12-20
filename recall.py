"""Read-only references. No path from a retrieved clip into auto-approval."""

import asyncio
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing

import numpy as np
from astrbot.api import logger

from .bili_course import load
from .catalog import _atomic_text
from .clip_library import norm
from .zhihu_learning import _SUSPECT


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


def remember_tieba(directory, url, source):
    if not source or not re.fullmatch(r"https://tieba\.baidu\.com/p/\d+\?pid=\d+", url):
        return
    record = {k: source[k] for k in ("topic", "title", "excerpt")}
    record["url"] = url
    text = json.dumps(record, ensure_ascii=False)
    path = directory / "tieba-sources" / (digest(text) + ".json")
    if not path.exists():
        _atomic_text(path, text)


def clean(s):
    text = re.sub(r"https?://\S+|@[\w.-]+|\d{6,}|[\w.-]+@[\w.-]+", " ", s)
    return " ".join(
        x for x in re.split(r"[\r\n]+", text) if not _SUSPECT.search(x)
    ).strip()


def sections(base, forums, owner=""):
    for p in (base / "documents").glob("*.md"):
        doc = p.read_text(encoding="utf-8-sig")
        meta, _, body = doc.partition("## 资料正文")
        if "- 平台：知乎\n" not in meta:
            continue
        match = re.search(r"来源：<(https://(?:www|zhuanlan)\.zhihu\.com/[^?>]+)", meta)
        if match:
            yield "zhihu", match[1], meta.splitlines()[0].lstrip("# "), body
    for p in (base / "tieba-sources").glob("*.json"):
        d = load(p)
        if d["topic"].removesuffix("吧") in forums:
            yield "tieba", d["url"], d["title"], d["excerpt"]

    from .video_store import archives
    from .video_store import link as video_link

    for key, folder, row in archives(base, owner):
        if not (folder / "lookup.json").is_file():
            continue
        bid = row.get("bv", key)
        link = video_link(bid, row.get("page", 1), 0)[:-1]
        rows = load(folder / "aligned.json")
        title = load(folder / "timeline.json")["title"]
        dm = load(folder / "danmaku.json")
        ev = load(folder / "evidence.json")
        for item in (load(folder / "candidates.json") or []) + (
            load(folder / "supplement" / "candidates.json") or []
        ):
            lines = list(
                dict.fromkeys(r["hard"] or r["text"] for r in item["dialogue"])
            )
            lines.extend(
                ("热评：" if item.get("kind") == "comment" else "弹幕：") + t
                for t in item.get("reaction", [])
            )
            yield "bili", item["url"], item["topic"], " / ".join(lines)
        for n in range(0, len(rows), 5):
            part = rows[n : n + 5]
            url = link + str(part[0]["start_ms"] // 1000)
            text = list(dict.fromkeys(r["hard"] or r["text"] for r in part))
            yield "bili", url, title, " / ".join(text)
            choices = dm[part[0]["danmaku_range"][0] : part[-1]["danmaku_range"][1]]
            msgs = list(
                dict.fromkeys(
                    msg
                    for _, msg in choices
                    if 3 <= len(msg) <= 60 and len(set(msg)) > 2
                )
            )
            if msgs:
                yield "bili_dm", url, title, "观众弹幕（非台词）：" + " / ".join(msgs)
        for x in ev.values():
            yield (
                "bili_scene",
                link + str(x["start_ms"] // 1000),
                title,
                x["visual"] + " 转写：" + x.get("asr", ""),
            )
        for msg in load(folder / "audience.json").get("comments", []):
            yield "bili_dm", link + "0", title, "观众热评（无时间戳）：" + msg


def material(base, forums, owner=""):
    result = {}
    for medium, url, title, text in sections(base, forums, owner):
        title = clean(title)[:80]
        text = clean(text)
        for n in range(0, len(text), 320):
            part = text[n : n + 360].strip()
            if len(norm(part)) < 4:
                continue
            key = digest(json.dumps([medium, url, title, part], ensure_ascii=False))
            result[key] = (medium, url, title, part)
    return result


def vector(values):
    x = np.asarray(values, dtype=np.float32)
    if x.ndim != 1 or not x.size or not np.all(np.isfinite(x)) or not np.linalg.norm(x):
        raise ValueError("invalid vector")
    return x / np.linalg.norm(x)


def source_stamp(root, sid, voices):
    """Track every input of sections(), including new archives and missing files."""
    from .video_store import archives, roots

    fingerprint = hashlib.sha256()

    def track(path):
        fingerprint.update(str(path).encode("utf8", "surrogatepass"))
        try:
            st = path.stat()
        except FileNotFoundError:
            fingerprint.update(b":missing;")
        else:
            fingerprint.update(
                f":{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns};".encode()
            )

    if voices:
        track(voices)
    for directory, pattern in (("documents", "*.md"), ("tieba-sources", "*.json")):
        for path in (root / directory).glob(pattern):
            track(path)
    for path in roots(root, sid):
        track(path / "index.json")
    for _, folder, _ in archives(root, sid):
        for name in (
            "lookup.json", "aligned.json", "timeline.json", "danmaku.json",
            "evidence.json", "candidates.json", "supplement/candidates.json", "audience.json",
        ):
            track(folder / name)
    return fingerprint.digest()


def vector_stamp(db):
    result = []
    for path in (db, db.with_name(db.name + "-wal")):
        try:
            st = path.stat()
            result.append((st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        except FileNotFoundError:
            result.append(None)
    return tuple(result)


class Recall:
    def __init__(self, plugin):
        self.plugin = plugin
        self.root = plugin.catalog.directory
        self.db = self.root / "corpus-vectors.sqlite3"
        self.job = None
        self.cache = None
        self.recent = {}
        self.lock = asyncio.Semaphore(2)
        self.query_vectors = {}
        self.inflight = {}
        self.refresh_lock = asyncio.Lock()
        self.last_inputs = None
        self.ready_scope = ""
        self.report_reuse = False

    def start(self):
        if self.plugin.config.get("recall_enabled", True):
            self.job = asyncio.create_task(self.loop())

    async def stop(self):
        if self.job:
            self.job.cancel()
            await asyncio.gather(self.job, return_exceptions=True)

    async def model(self):
        name = self.plugin.config.get("recall_provider", "")
        if not name:
            providers = self.plugin.context.get_all_embedding_providers()
            if not providers:
                raise ValueError("embedding unavailable")
            name = providers[0].provider_config["id"]
        provider = await self.plugin.context.provider_manager.get_provider_by_id(name)
        if not provider or not hasattr(provider, "get_embeddings"):
            raise ValueError("embedding unavailable")
        info = provider.provider_config
        return provider, digest(
            json.dumps(
                [name, info.get("embedding_model"), info.get("embedding_dimensions")]
            )
        )

    def open(self):
        db = sqlite3.connect(self.db, timeout=4)
        db.execute(
            "CREATE TABLE IF NOT EXISTS vec (k TEXT,provider TEXT,v BLOB,PRIMARY KEY(k,provider))"
        )
        return db

    def read(self, token, wanted):
        with closing(self.open()) as db:
            return {
                k: np.frombuffer(v, dtype=np.float32)
                for k, v in db.execute("select k,v from vec where provider=?", (token,))
                if k in wanted
            }

    def write(self, batch):
        with closing(self.open()) as db, db:
            db.executemany("INSERT OR REPLACE INTO vec VALUES(?,?,?)", batch)

    @staticmethod
    def build_cache(token, rows, vectors):
        keys = [k for k in rows if k in vectors]
        if keys:
            return (
                token,
                [rows[k] for k in keys],
                np.stack([vectors[k] for k in keys]),
            )
        return None

    def video_ready(self, bv, page):
        from .public_voice import scope
        from .video_store import link

        return getattr(self, "ready_scope", "") == scope(self.plugin.config) and link(
            bv, page, 0
        )[:-1] in getattr(self, "video_links", set())

    def _read_sources(self, forums, sid, voices, include_alt, token):
        rows = material(self.root, forums, sid)
        if voices:
            for url, rec in load(voices).items():
                pattern = rec["sample"]
                alt = rec.get("alternate")
                if alt and include_alt:
                    pattern = dict(
                        pattern,
                        alternate={k: alt[k] for k in ("situation", "expression")},
                    )
                content = json.dumps(pattern, ensure_ascii=False)
                rows[digest("technique" + url + content)] = (
                    "technique",
                    url,
                    content,
                    pattern.get("situation", "") + " " + pattern["technique"],
                )
        vectors = self.read(token, rows)
        pending = [k for k in rows if k not in vectors]
        return rows, vectors, pending, self.build_cache(token, rows, vectors)

    async def refresh(self):
        async with self.refresh_lock:
            await self._refresh()

    async def _refresh(self):
        from .public_voice import file_for, owner, scope

        if not self.plugin.context.get_all_embedding_providers():
            self.cache = self.last_inputs = None
            self.ready_scope = ""
            return
        prov, token = await self.model()
        cfg = self.plugin.config

        def settings():
            return (
                scope(cfg),
                frozenset(s.strip().removesuffix("吧") for s in cfg.get("tieba_learning_forums", [])
                          if isinstance(s, str)),
                bool(cfg.get("dedup_examples")),
            )

        sid, forums, include_alt = initial = settings()
        voices = file_for(self.plugin) if owner(cfg) else None
        started = time.monotonic()
        source = await asyncio.to_thread(source_stamp, self.root, sid, voices)
        before = await asyncio.to_thread(vector_stamp, self.db)
        if initial != settings():
            return
        if self.cache is not None and self.last_inputs == (initial, token, source, before):
            if self.report_reuse:
                logger.info("原文索引无变化，复用 %d 条，检查耗时 %.1f ms",
                            len(self.cache[1]), (time.monotonic() - started) * 1000)
                self.report_reuse = False
            return
        self.last_inputs = None
        self.ready_scope = ""
        rows, vectors, pending, partial = await asyncio.to_thread(
            self._read_sources, forums, sid, voices, include_alt, token
        )
        if initial != settings():
            return
        if pending:
            if source != await asyncio.to_thread(source_stamp, self.root, sid, voices):
                return
            if initial != settings():
                return
            self.cache = partial
        for n in range(0, len(pending), 10):
            keys = pending[n : n + 10]
            texts = [
                (rows[k][2] + " " + rows[k][3])
                if rows[k][0] in ("zhihu", "tieba")
                else rows[k][3]
                for k in keys
            ]
            values = await asyncio.wait_for(prov.get_embeddings(texts), 40)
            if len(values) != len(keys):
                raise ValueError("incomplete embedding")
            batch = {k: vector(v) for k, v in zip(keys, values)}
            await asyncio.to_thread(
                self.write, [(k, token, v.tobytes()) for k, v in batch.items()]
            )
            vectors.update(batch)
            await asyncio.sleep(0.25)
        complete = await asyncio.to_thread(self.build_cache, token, rows, vectors) if pending else partial
        after = await asyncio.to_thread(vector_stamp, self.db)
        if source != await asyncio.to_thread(source_stamp, self.root, sid, voices):
            return
        if initial != settings():
            return
        self.cache = complete
        if len(vectors) == len(rows) and scope(cfg) == sid:
            if pending or before == after:
                self.last_inputs = (initial, token, source, after)
                self.report_reuse = True
            self.ready_scope = sid
            from collections import Counter

            self.video_counts = Counter(
                v[1].split("?")[0]
                + "?p="
                + v[1].split("?p=")[1].split("&")[0].split("#")[0]
                if "?p=" in v[1]
                else v[1].split("?")[0].split("#")[0]
                for v in rows.values()
                if v[0].startswith("bili")
            )
            self.video_links = {
                v[1].split("t=")[0] + "t="
                for v in rows.values()
                if v[0] == "bili_scene"
            }
        elapsed = time.monotonic() - started
        if elapsed >= 3:
            logger.info(f"原文索引后台刷新 {elapsed:.2f}s，条目 {len(rows)}，新增 {len(pending)}")
        if pending:
            logger.info(f"跨平台原文索引新增 {len(pending)}，可查 {len(vectors)}")

    async def loop(self):
        await asyncio.sleep(1)
        while self.plugin.config.get("recall_enabled", True):
            try:
                await self.refresh()
            except Exception as e:
                logger.warning(f"跨平台原文索引待补齐 ({type(e).__name__})")
            await asyncio.sleep(
                max(
                    60,
                    min(
                        3600, int(self.plugin.config.get("recall_refresh_seconds", 180))
                    ),
                )
            )

    async def query_vector(self, provider, token, group, text):
        # Session-scoped ephemeral vectors only. Never reuse scores, approvals or replies.
        from .public_voice import scope

        key = (
            id(provider),
            token,
            scope(self.plugin.config),
            digest(group),
            digest(text),
        )
        now = time.monotonic()
        cached = self.query_vectors.get(key)
        if cached and cached[0] > now:
            return cached[1]
        if key in self.inflight:
            return await asyncio.shield(self.inflight[key])

        async def compute():
            result = vector(await provider.get_embedding(text))
            if len(self.query_vectors) >= 96:
                self.query_vectors.pop(next(iter(self.query_vectors)))
            self.query_vectors[key] = (time.monotonic() + 120, result)
            return result

        task = self.inflight[key] = asyncio.create_task(compute())
        try:
            return await task
        finally:
            self.inflight.pop(key, None)

    async def rank(self, text, group=""):
        cache = self.cache
        if not cache or self.lock.locked():
            return None
        async with self.lock:
            provider, token = await self.model()
            if cache[0] != token:
                return None
            q = await self.query_vector(provider, token, group, text)
        scores = np.einsum("ij,j->i", cache[2], q)
        choices = []
        best = {}
        style_hits = []
        order = np.argsort(-scores)
        if self.plugin.config.get("enable_style_learning") and self.plugin.config.get(
            "zhihu_auto_adopt_style"
        ):
            for i in order:
                if float(scores[i]) < 0.5:
                    break
                entry = cache[1][i]
                if entry[0] != "technique":
                    continue
                weight = self.plugin.weights.weight(group, entry[1])
                if weight:
                    style_hits.append((float(scores[i]) * weight, entry))
            style_hits = sorted(style_hits, key=lambda x: -x[0])[:4]
        strongest = next(
            (float(scores[i]) for i in order if cache[1][i][0] != "technique"), 0.0
        )
        for i in order:
            score = float(scores[i])
            item = cache[1][i]
            if item[0] == "technique":
                continue
            if score < max(
                0.0,
                min(1.0, float(self.plugin.config.get("recall_min_similarity", 0.55))),
            ):
                break
            medium, url, title, body = item
            if score < strongest - 0.065:
                break
            if url in best or best.get(medium, 0) >= 3:
                continue
            choices.append((score, item))
            best[medium] = best.get(medium, 0) + 1
            best[url] = 1
            if len(choices) >= 7:
                break
        # Prefer the actual line over a long scene summary; score titles as supporting evidence.
        query = norm(text)
        tokens = {query[i : i + 2] for i in range(len(query) - 1)}

        def relevance(row):
            score, (medium, url, title, body) = row
            normalized = norm(title)
            overlap = sum(t in normalized for t in tokens)
            return (
                score
                + 0.014 * min(4, overlap)
                - (0.022 if medium.endswith(("_dm", "_scene")) else 0)
            )

        return sorted(choices, key=relevance, reverse=True) + style_hits

    async def match(self, q, group):
        choices = await self.rank(q, group)
        if not choices or self.lock.locked():
            return None
        now = time.monotonic()
        choices = [
            h for h in choices if now - self.recent.get((group, h[1][1]), -1e6) > 900
        ]
        if not choices:
            return None
        # Two independent, uncommon anchors can establish a match even if the wording changed.
        query = norm(q)
        pool = self.cache[1]
        rare = {}
        threshold = max(3, len(pool) // 75)

        def uncommon(pair):
            if pair not in rare:
                count = 0
                for _, _, title, body in pool:
                    if pair in title + body:
                        count += 1
                        if count > threshold:
                            break
                rare[pair] = count <= threshold
            return rare[pair]

        def anchors(h):
            score, (_, _, title, body) = h
            if score < 0.60:
                return 0
            found = norm(title + body)
            weight = 0
            pos = 0
            while pos < len(query) - 1:
                pair = query[pos : pos + 2]
                if pair in found and uncommon(pair):
                    weight += 1
                    pos += 2
                else:
                    pos += 1
            return weight

        weight, strong = max(
            ((anchors(h), h) for h in choices), key=lambda pair: pair[0]
        )
        if strong[1][0] != "technique" and weight >= 2:
            return strong
        from .zhihu_learning import _generate

        cfg = self.plugin.config
        from .learning_config import choose

        pid = choose(cfg, "recall_gate_provider")
        items = {}
        for i, (_, item) in enumerate(choices, 1):
            if item[0] == "technique":
                sample = json.loads(item[2])
                items[str(i)] = ["接法", sample.get("technique",""), sample.get("trigger","")]
            else:
                items[str(i)] = [item[2], item[3]]
        async with self.lock:
            answer = await _generate(
                self.plugin.context,
                pid,
                cfg["style_recall_gate"],
                {"群聊": q, "引文": items},
            )
        answer = answer.strip().strip("。.")
        if answer not in items:
            return None
        return choices[int(answer) - 1]

    async def reference(self, text, group):
        q = clean(text)
        if (
            not self.plugin.config.get("recall_enabled", True)
            or not self.cache
            or not 6 <= len(norm(q)) <= 180
            or _SUSPECT.search(text)
            or re.search(r"\d{6,}|验证码|手机号|家庭住址|身份证|私密|口令", text)
        ):
            return
        try:
            hit = await asyncio.wait_for(self.match(q, group), 3.8)
        except Exception:
            return
        if not hit:
            return
        score, (medium, url, title, body) = hit
        now = time.monotonic()
        if now - self.recent.get((group, url), -1e6) < 900:
            return
        self.recent = {k: v for k, v in self.recent.items() if now - v < 900}
        self.recent[(group, url)] = now
        if medium == "technique":
            from .public_voice import file_for
            rec = (load(file_for(self.plugin)) or {}).get(url)
            if not rec:
                return
            if rec.get("platform") == "bili":
                from .voice_examples import render, examples, PREFIX
                text = render(examples(rec))
                return PREFIX + " · " + text if text else None
            return (
                "已通过跨话题盲测的一种可选写法。只借关系，用眼前的人与事回一句。别复述原话，不合适就忽略。"
                + title
            )
        return (
            self.plugin.config["style_recall_prompt"]
            + "\n"
            + json.dumps(
                {"来源类别": medium, "出处": title, "片段": body, "链接": url},
                ensure_ascii=False,
            )
        )
