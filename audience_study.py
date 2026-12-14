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
            def valid(plan, sources):
                return reaction_job(data, rows, evidence, origin, sources, plan, window)

            def ad_only(x):
                a, b = x.get("first"), x.get("last")
                return (is_dm and type(x.get("id")) is int and x["id"] in ids
                        and type(a) is int and type(b) is int and 1 <= a <= b <= len(rows)
                        and any(r["ad"] for r in rows[a-1:b]))

            async def propose(sources, repair=False):
                args = {"标题": data["title"], "原片格号与毫秒": context, "画面": visual,
                        "弹幕编号与毫秒" if is_dm else "热评编号，无时间": sources}
                tip = ""
                if is_dm:
                    tip = "保留原始编号。first、last 用原片格号，不能把弹幕编号、毫秒或批内序号当作格号。"
                    if repair:
                        args["各弹幕可对齐的邻近非广告格号"] = {
                            k: [i for i in context if not rows[i-1].get("ad")
                                and rows[i-1]["start_ms"]-window <= when <= rows[i-1]["end_ms"]+window]
                            for k,(when,_) in sources.items()}
                if repair:
                    tip += "只复核所列编号的证据，证据不足时不提取，禁止编造。"
                raw = await generate(p.context,route,guide("style_bili_"+origin)+"\n"+tip,args)
                values = _model_json(raw,48000)
                if not isinstance(values,list) or not all(isinstance(x,dict) for x in values):
                    raise ValueError("response schema")
                return values

            fix = key + ":evidence"
            try:
                if fix in cache:
                    good, missing = cache[fix]
                else:
                    proposed = await propose(ids)
                    good, missing = [], []
                    for item in proposed:
                        if valid(item,ids):
                            good.append(item)
                        elif not ad_only(item):
                            n=item.get("id")
                            if type(n) is not int or n not in ids:
                                raise ValueError("invalid source id")
                            missing.append(n)
                    if missing:
                        cache[fix]=[good,missing]
                        write(path, cache)
                if missing:
                    subset={k:ids[k] for k in missing}
                    corrected=await propose(subset,True)
                    for item in corrected:
                        if not valid(item,subset) and not ad_only(item):
                            raise ValueError("unmatched evidence")
                    good=good+[x for x in corrected if valid(x,subset)]
                cache[key]=good
                cache.pop(fix,None)
            except (ValueError, TimeoutError):
                if fix in cache or end - start <= 12 or not cfg["bili_split"]:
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
