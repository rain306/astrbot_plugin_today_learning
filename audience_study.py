"""Independent, evidence-bound reactions. Never align untimed comments to speech."""

import json
from bisect import bisect_left

from .learning_config import choose, generate
from .video_store import digest, link, read, write
from .zhihu_learning import _SUSPECT, _model_json


def reaction_job(data, rows, evidence, origin, src, plan, window):
    n = plan.get("id")
    if type(n) is not int or n not in src:
        return
    when, value = src[n]
    if (
        not isinstance(value, str)
        or _SUSPECT.search(value)
        or not 1 <= len(value) <= 300
    ):
        return
    if origin == "danmaku":
        a, b = plan.get("first"), plan.get("last")
        if (
            type(a) is not int
            or type(b) is not int
            or not 1 <= a <= b <= len(rows)
            or b - a > 18
        ):
            return
        clip = rows[a - 1 : b]
        if not clip[0]["start_ms"] - window <= when <= clip[-1]["end_ms"] + window:
            return
        if any(x.get("ad") for x in clip):
            return
        visual = evidence[str(clip[-1]["asr_block"])]["visual"]
        at = when
    else:
        clip = []
        visual = data["title"]
        at = None
    summary = plan.get("insight")
    topic = plan.get("topic")
    if not all(
        isinstance(s, str) and s.strip() and not _SUSPECT.search(s)
        for s in (summary, topic)
    ):
        return
    bv = data["bvid"]
    sig = digest(
        json.dumps(
            [origin, value, [r["hard"] or r["text"] for r in clip]], ensure_ascii=False
        )
    )
    url = (
        link(bv, data.get("page", 1), None if at is None else at // 1000)
        + "#"
        + origin
        + "-"
        + sig[:16]
    )
    return dict(
        source_id=bv,
        cid=data["cid"],
        url=url,
        fingerprint=sig,
        kind=origin,
        title=data["title"],
        dialogue=clip,
        visual=visual,
        reaction=[value],
        start_ms=at,
        topic=topic[:55],
        insight=summary[:160],
        targets=["retort", "expression"],
    )


async def extract(p, folder, data, rows, evidence, viewers, guide, origin):
    cfg = p.config
    path = folder / (origin + "-plans.json")
    cache = read(path)
    is_dm = origin == "danmaku"
    if is_dm:
        from .course_archive import reviewed_rows

        rows = reviewed_rows(rows, evidence)
    items = viewers["danmaku"] if is_dm else [(None, x) for x in viewers["comments"]]
    if not items:
        return []
    route = choose(cfg, "bili_" + origin + "_provider")
    stamps = [r["start_ms"] for r in rows]
    window = max(0, min(12000, int(cfg["bili_window_ms"])))
    result = {}

    async def segment(start, end):
        ids = {i + 1: items[i] for i in range(start, end)}
        key = f"{start}-{end}"
        if key not in cache:
            if is_dm:
                lo = max(0, bisect_left(stamps, items[start][0] - window) - 2)
                hi = min(len(rows), bisect_left(stamps, items[end - 1][0] + window) + 2)
                context = {
                    i + 1: [r["start_ms"], r["hard"] or r["text"]]
                    for i, r in enumerate(rows)
                    if lo <= i < hi
                }
                visual = {
                    i + 1: evidence[str(rows[i]["asr_block"])]["visual"]
                    for i in range(lo, hi)
                    if i == lo or rows[i]["asr_block"] != rows[i - 1]["asr_block"]
                }
            else:
                context = {}
                visual = [v["visual"] for v in evidence.values()]
                if viewers.get("comment_visual"):
                    visual.append(
                        "热评配图概览，未对齐具体评论：" + viewers["comment_visual"]
                    )
            try:
                raw = await generate(
                    p.context,
                    route,
                    guide("style_bili_" + origin),
                    {
                        "标题": data["title"],
                        "原片格号与毫秒": context,
                        "画面": visual,
                        "弹幕编号与毫秒" if is_dm else "热评编号，无时间": ids,
                    },
                )
                proposed = _model_json(raw, 48000)
                if not isinstance(proposed, list) or not all(
                    isinstance(x, dict) for x in proposed
                ):
                    raise ValueError("response schema")
                if proposed and not any(
                    reaction_job(data, rows, evidence, origin, ids, x, window)
                    for x in proposed
                ):

                    def ad_only(x):
                        a, b = x.get("first"), x.get("last")
                        return (
                            is_dm
                            and type(x.get("id")) is int
                            and x["id"] in ids
                            and type(a) is int
                            and type(b) is int
                            and 1 <= a <= b <= len(rows)
                            and any(r["ad"] for r in rows[a - 1 : b])
                        )

                    if not all(ad_only(x) for x in proposed):
                        raise ValueError("unmatched evidence")
                    proposed = []
                cache[key] = proposed
            except (ValueError, TimeoutError):
                if end - start <= 12 or not cfg["bili_split"]:
                    raise
                cache[key] = "split"
            write(path, cache)
        if cache[key] == "split":
            mid = (start + end) // 2
            await segment(start, mid)
            await segment(mid, end)
        else:
            for prop in cache[key]:
                x = reaction_job(data, rows, evidence, origin, ids, prop, window)
                if x:
                    result[x["fingerprint"]] = x

    batch = 90 if is_dm else max(5, min(100, int(cfg.get("bili_comment_batch", 25))))
    for n in range(0, len(items), batch):
        await segment(n, min(len(items), n + batch))
    return list(result.values())
