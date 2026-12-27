"""Rotating read-only SDK sampling of public discussions."""

import asyncio
import hashlib
import re
from datetime import datetime, timedelta, timezone

from astrbot.api import logger

from .queue_io import finish_io
from .tieba import _forum_name, _public_read, sdk_images
from .zhihu_learning import _quoted_text

ZONE = timezone(timedelta(hours=8))


def anonymize(v):
    return _quoted_text(
        re.sub(r"https?://\S+|@[^\s：:]+|(?<!\d)\d{5,}(?!\d)", "[省略]", v), 160
    )


def dialogue(parent, tid):
    if parent.floor < 2 or parent.tid != tid or not parent.pid:
        return
    comments = [x for x in parent.comments if x.tid == tid and x.ppid == parent.pid]
    turns = sorted([parent, *comments], key=lambda t: t.create_time)
    turns = [x for x in turns if x.text.strip() and x.author_id][:8]
    ids = list(dict.fromkeys(x.author_id for x in turns))
    if len(ids) < 2 or len(turns) < 3:
        return
    aliases = {v: "发言者" + str(i) for i, v in enumerate(ids, 1)}
    lines = []
    unique = set()
    links = 0
    for row in turns:
        val = anonymize(row.text)
        target = getattr(row, "reply_to_id", None)
        tag = ""
        if target in aliases and target != row.author_id:
            tag = "回应" + aliases[target]
            links += 1
        key = re.sub(r"[\W\d_]+", "", val).casefold()
        if len(key) >= 4 and key.strip("哈啊额哦嘿嗯呵") and key != "省略":
            unique.add(key)
        if val:
            lines.append(aliases[row.author_id] + tag + "：" + val)
    body = "。".join(lines)
    if len(unique) >= 3 and links and len(body) >= 20:
        return body, min(links, 4), len(unique)


async def pick(name, config, seen):
    words = [
        str(w).casefold()
        for w in config.get("tieba_learning_priority_words", [])
        if str(w).strip()
    ]

    def score(s):
        return sum(w in s.casefold() for w in words)

    batch = await _public_read(lambda c: c.get_threads(name, rn=30))
    if batch.err or _forum_name(batch.forum.fname) != name:
        raise ValueError("forum")
    rows = [
        r
        for r in batch.objs
        if r.tid
        and not r.is_top
        and not re.search("水楼|经验楼|签到楼|水经验|纯水帖", r.title)
    ]
    rows.sort(key=lambda r: -score(r.title))
    best = None
    for r in rows[: max(1, min(10, int(config.get("tieba_learning_read_limit", 3))))]:
        await asyncio.sleep(1.5)
        page = await _public_read(
            lambda c, tid=r.tid: c.get_posts(
                tid,
                pn=1,
                rn=24,
                with_comments=True,
                comment_rn=8,
                comment_sort_by_agree=False,
            )
        )
        if page.err:
            raise ValueError("comments")
        if _forum_name(page.forum.fname) != name or page.thread.tid != r.tid:
            continue
        for floor in page.objs:
            key = hashlib.sha256(f"sdk-style:{r.tid}:{floor.pid}".encode()).hexdigest()[
                :24
            ]
            url = f"https://tieba.baidu.com/p/{r.tid}?pid={floor.pid}"
            if key in seen or url in seen:
                continue
            result = dialogue(floor, r.tid)
            if not result:
                continue
            body, links, total = result
            rank = (score(r.title + body), links, total)
            if not best or rank > best[0]:
                best = (
                    rank,
                    key,
                    dict(
                        topic=name,
                        url=url,
                        title=anonymize(r.title),
                        excerpt=body,
                        images=[
                            image
                            for row in (floor, *floor.comments, r)
                            for image in sdk_images(row)
                        ][:8],
                    ),
                )
    return best


async def collect(p):
    from .bili_course import dump, load

    cfg = p.config
    root = p.zhihu_archive.tieba_inbox
    await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
    hist = root.parent / "native-rotation.json"
    while True:
        try:
            now = datetime.now(ZONE)
            day = now.strftime("%Y-%m-%d")
            schedule = sorted(
                set(
                    x
                    for x in cfg.get("tieba_learning_times", [])
                    if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", x)
                )
            )
            boards = list(
                dict.fromkeys(
                    _forum_name(x)
                    for x in cfg.get("tieba_learning_forums", [])
                    if x.strip()
                )
            )[:20]
            slot = now.strftime("%H:%M")
            state = await asyncio.to_thread(load, hist) if boards and slot in schedule else {}
            if (
                boards
                and slot in schedule
                and state.get("last") != day + slot
                and p.zhihu_archive._daily_learning_limit("tieba")
                and p.zhihu_archive._learning_channels()
                and p.zhihu_archive.public_targets()
                and await asyncio.to_thread(lambda: len(list(root.glob("*.json"))) < 64)
            ):
                board = boards[int(state.get("cursor", 0)) % len(boards)]
                state.update(
                    last=day + slot,
                    cursor=(int(state.get("cursor", 0)) + 1) % len(boards),
                )
                await finish_io(dump, hist, state)
                seen = set(state.get("seen", [])) | set(
                    await asyncio.to_thread(load, p.zhihu_archive.learning_path)
                )
                best = await pick(board, cfg, seen)
                if best:
                    _, key, doc = best
                    from .vision import observe

                    visual = await observe(p, "tieba", key, doc.pop("images", []))
                    if visual:
                        doc["visual"] = anonymize(visual)
                    if not await asyncio.to_thread((root / (key + ".json")).exists):
                        await finish_io(dump, root / (key + ".json"), doc)
                    state["seen"] = (state.get("seen", []) + [key])[-3000:]
                    await finish_io(dump, hist, state)
                logger.info("贴吧采样 %s 进入筛选 %s", board, bool(best))
        except Exception as exc:
            logger.warning("公开对话采样暂不可用 (%s)", type(exc).__name__)
        await asyncio.sleep(max(5, min(45, int(cfg.get("tieba_poll_seconds", 25)))))
