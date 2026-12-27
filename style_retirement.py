"""Reconcile terminal external style rejections with the exact memory receipts."""
import asyncio
import hashlib
import json
import time
from pathlib import Path

from astrbot.api import logger
from .bili_course import dump, load
from .public_voice import scope, file_for
from .integrations import _learning_service, _style_review_model, standalone


def key(value):
    return hashlib.sha256(value.encode()).hexdigest()


def ledger(p):
    return Path(p.catalog.directory) / "style-memory-links.json"


def link(p, group, progress, source):
    review = str(progress.get("review_id", ""))
    mid = str(progress.get("memory_id", ""))
    if not review.isdecimal() or not mid.isdecimal() or progress.get("style_adoption") != "approved":
        return
    if group != scope(p.config):
        return
    path = ledger(p)
    data = load(path)
    data[review] = dict(mid=int(mid), scope=group, group=key(group),
                        url=source["source_url"], source=source["source"], topic=source["topic"])
    dump(path, data)


async def decisions(context, ids):
    from sqlalchemy import select
    service = _learning_service(context)
    model = _style_review_model(context)
    found = {}
    async with service._db.get_session() as session:
        for start in range(0, len(ids), 300):
            result = await session.execute(select(
                model.id, model.group_id, model.status, model.metadata_
            ).where(model.type == "style_learning", model.id.in_(ids[start:start+300])))
            for rid, group, status, metadata in result:
                if isinstance(metadata, str):
                    metadata = json.loads(metadata)
                if isinstance(metadata, dict):
                    found[str(rid)] = (str(group), status, metadata)
    return found


def matches(row, review):
    if not review:
        return False
    group, status, meta = review
    return (status == "rejected" and key(group) == row["group"]
            and meta.get("source") == row["source"] and meta.get("source_url") == row["url"]
            and meta.get("topic") == row["topic"])


async def remove(lm, row, persona):
    doc = await lm.get_memory_record(row["mid"])
    if not doc:
        # A failed read is not proof of deletion.
        return False
    meta = doc["metadata"]
    if isinstance(meta, str):
        meta = json.loads(meta)
    session = str(meta.get("session_id") or "")
    group = session.split(":GroupMessage:")[-1]
    if not (doc["id"] == row["mid"] and meta.get("category") == "external_style_idea"
            and meta.get("persona_id") == persona and key(group) == row["group"]
            and meta.get("source_url") == row["url"] and meta.get("source") == row["source"]
            and meta.get("topic") == row["topic"]):
        return False
    return await lm.delete_memory(row["mid"])


async def reconcile(p):
    from .shared import engine
    from .public_voice import owner
    sid = scope(p.config)
    persona = owner(p.config)
    path = ledger(p)
    receipts = await asyncio.to_thread(load, path)
    rows = {i:r for i,r in receipts.items() if r["scope"] == sid and not r.get("removed")}
    if not rows or not sid or standalone(p.context) or not p.config.get("use_self_learning", True):
        return
    if not await p.exchange.valid(persona):
        return
    reviews = await decisions(p.context, [int(i) for i in rows])
    for i, row in rows.items():
        if not matches(row, reviews.get(i)):
            continue
        if scope(p.config) != sid or not await p.exchange.valid(persona):
            return
        current = load(path)
        if current.get(i) != row:
            continue
        url = row["url"]
        others = [j for j, other in current.items() if j != i and other["scope"] == sid
                  and other["url"] == url and not other.get("removed")]
        if not any(not matches(current[j], reviews.get(j)) for j in others):
            voices = file_for(p)
            pool = load(voices)
            if url in pool:
                del pool[url]
                dump(voices, pool)
                p.recall.cache = None
                p.exchange._public_terms = (None, ())
        if not p.config.get("use_living_memory", True):
            continue
        lm = engine(p)
        if not lm:
            return
        latest = await decisions(p.context, [int(i)])
        if not matches(row, latest.get(i)) or scope(p.config) != sid or lm is not engine(p):
            continue
        if any(other["mid"] == row["mid"] and j != i for j,other in current.items()):
            continue
        if not await remove(lm, row, persona):
            logger.warning("淘汰手法的记忆回执未通过核对，已保留待检查")
            continue
        current = load(path)
        if current.get(i) == row:
            current[i]["removed"] = int(time.time())
            dump(path, current)
        logger.info("已移除复评淘汰的手法记忆 id=%s", row["mid"])


async def watch(p):
    while True:
        try:
            await reconcile(p)
        except Exception as exc:
            logger.warning("手法记忆同步延后 (%s)", type(exc).__name__)
        await asyncio.sleep(300)
