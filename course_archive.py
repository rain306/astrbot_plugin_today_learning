"""Full video learning, cached transcripts and real frames. No recommendation or write calls."""

import asyncio
import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from astrbot.api import logger

from .catalog import _atomic_text
from .spending import BudgetWait, Guard
from .video_store import ident, link, owner_dir, record
from .zhihu_learning import _SUSPECT, _comparison_text, _model_json

ALLOWED = {
    "knowledge",
    "expression",
    "retort",
    "initiate",
    "multi_turn",
    "avoid",
    "persona",
}


def dump(path, value):
    _atomic_text(path, json.dumps(value, ensure_ascii=False))


def load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def clean(value, n=220):
    s = re.sub(r"\s+", " ", str(value or "")).strip()
    s = re.sub(r"(https?://\S+|@[\w-]+|\d{6,}|[\w.-]+@[\w.-]+)", "〔略〕", s)
    return s[:n]


def safe_url(url, domains):
    if url.startswith("//"):
        url = "https:" + url
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not any(
        (parts.hostname or "").endswith("." + d) for d in domains
    ):
        raise ValueError("host " + str(parts.hostname))
    return (
        "https://"
        + parts.netloc
        + parts.path
        + ("?" + parts.query if parts.query else "")
    )


async def media(api, vid, file):
    data = (
        await api._get_json(
            "/x/player/wbi/playurl",
            dict(bvid=vid.bvid, cid=vid.cid, qn=16, fnval=0, fnver=0, fourk=0),
            wbi=True,
            referer=vid.link,
        )
    )["data"]
    urls = data.get("durl") or []
    if len(urls) != 1 or "mp4" not in str(data.get("format", "")).lower():
        raise ValueError("no single mp4")
    url = safe_url(urls[0]["url"], ["bilivideo.com", "bilivideo.cn"])
    expected = int(urls[0]["size"])
    if not 0 < expected < 120 * 1024**2:
        raise ValueError("media size")
    await api.guard.before_read()
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=120)
    ) as session:
        from urllib.parse import urljoin

        for hop in range(4):
            res = await session.get(
                url,
                headers={"Referer": vid.link, "User-Agent": api.user_agent},
                allow_redirects=False,
            )
            if res.status not in (301, 302, 303, 307, 308):
                break
            res.release()
            url = safe_url(
                urljoin(url, res.headers.get("Location", "")),
                ["bilivideo.com", "bilivideo.cn", "yirujs.com"],
            )
        async with res:
            if res.status != 200:
                raise ValueError("media status " + str(res.status))
            with file.with_suffix(".part").open("wb") as f:
                async for chunk in res.content.iter_chunked(131072):
                    if f.tell() + len(chunk) > expected:
                        raise ValueError("media length")
                    f.write(chunk)
                if f.tell() != expected:
                    raise ValueError("incomplete media")
            file.with_suffix(".part").replace(file)


async def timeline(api, vid, season):
    player = (
        await api._get_json(
            "/x/player/wbi/v2",
            {"bvid": vid.bvid, "cid": vid.cid},
            wbi=True,
            referer=vid.link,
        )
    )["data"]
    tracks = player.get("subtitle", {}).get("subtitles") or []
    tracks = [x for x in tracks if "zh" in x.get("lan", "") and x.get("subtitle_url")]
    raw = []
    lang = "none"
    if tracks:
        track = min(tracks, key=lambda t: t["lan"].startswith("ai-"))
        lang = track["lan"]
        url = safe_url(
            track["subtitle_url"],
            ["bilibili.com", "hdslb.com", "biliapi.net", "bilivideo.com"],
        )
        raw = json.loads(await api._get_text(url, referer=vid.link)).get("body", [])
    spans = []
    for x in raw:
        txt = clean(x.get("content"), 500)
        a, b = round(float(x["from"]) * 1000), round(float(x["to"]) * 1000)
        if not txt or not 0 <= a < b:
            continue
        if spans and spans[-1]["text"] == txt and a <= spans[-1]["to"] + 200:
            spans[-1]["to"] = b
        else:
            spans.append({"from": a, "to": b, "text": txt})
    # Sample silent gaps too. Preserve original time bounds and missing evidence.
    rows = []
    end = 0
    for span in spans + [{"from": vid.duration * 1000}]:
        gap = span["from"] - end
        if gap >= 2500:
            for start in range(end, span["from"] - 600, 2400):
                rows.append(
                    {"from": start, "to": min(span["from"], start + 2400), "text": ""}
                )
        if "to" in span:
            rows.append(span)
            end = max(end, span["to"])
    if not rows:
        raise ValueError("empty timeline")
    return dict(
        bvid=vid.bvid,
        mid=vid.mid,
        cid=vid.cid,
        title=vid.title,
        season=season,
        duration=vid.duration,
        lang=lang,
        raw=raw,
        rows=rows,
        chapters=player.get("view_points") or [],
    )


async def process(*args):
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-filter_threads",
        "1",
        "-y",
        *map(str, args),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(proc.wait(), 100)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise ValueError("ffmpeg failed")


async def prepare(api, bvid, folder, course):
    if bvid not in course.bvs:
        raise ValueError("out of scope")
    folder.mkdir(exist_ok=True, parents=True)
    target = folder / "timeline.json"
    file = folder / "input.mp4"
    if not target.exists() or not file.exists():
        vid = await api.video_info(bvid)
        if (
            (course.up and vid.mid != course.up)
            or vid.bvid != bvid
            or not 0 < vid.duration <= 1800
        ):
            raise ValueError("wrong source")
        if not target.exists():
            dump(
                target, dict(await timeline(api, vid, course.season), page=course.page)
            )
        if load(target).get("cid") != vid.cid:
            raise ValueError("cached page mismatch")
        if not file.exists():
            await media(api, vid, file)
    data = load(target)
    if (
        data.get("page", 1) != course.page
        or data["bvid"] != bvid
        or (course.up and data["mid"] != course.up)
        or data["season"] != course.season
    ):
        raise ValueError("invalid cache")
    return data


def make_sheet(folder, rows, start):
    from PIL import Image, ImageDraw

    slab = rows[start : start + 20]
    out = Image.new("RGB", (448 * 4, 252 * ((len(slab) + 3) // 4)))
    pics = sorted(folder.glob("shot-*.jpg"))
    if not pics:
        raise ValueError("no frames")
    for j, row in enumerate(slab):
        idx = min(len(pics) - 1, max(0, int((row["from"] + row["to"]) / 1000)))
        with Image.open(pics[idx]) as src:
            frame = src.resize((448, 252))
            draw = ImageDraw.Draw(frame)
            draw.rectangle((0, 0, 52, 26), fill="black")
            draw.text((4, 1), str(start + j + 1), fill="white", font_size=20)
            out.paste(frame, (448 * (j % 4), 252 * (j // 4)))
    dst = folder / "timeline.jpg"
    out.save(dst, quality=90)
    return str(dst)


async def enrich(plugin, folder, data, guide):
    ctx = plugin.context
    cfg = plugin.config
    rows = data["rows"]
    file = folder / "input.mp4"
    parts = folder / "evidence.json"
    evidence = load(parts)

    sections = range(0, len(rows), 20)
    pid = cfg.get("bili_audio_provider", "")
    stt = await ctx.provider_manager.get_provider_by_id(pid) if pid else None
    if pid and not stt:
        raise ValueError("audio provider unavailable")
    for block in evidence.values():
        if block.get("visual_incomplete") or not block.get("visual"):
            block.pop("visual", None)

    if len(list(folder.glob("shot-*.jpg"))) < max(1, data["duration"] * 2 - 4) and any(
        str(i) not in evidence or "visual" not in evidence[str(i)] for i in sections
    ):
        await process(
            "-i",
            file,
            "-an",
            "-vf",
            "fps=2,scale=448:252",
            "-threads",
            "1",
            "-q:v",
            "4",
            folder / "shot-%05d.jpg",
        )
    for start in sections:
        block = evidence.setdefault(str(start), {})
        segment = rows[start : start + 20]
        begin, end = segment[0]["from"], segment[-1]["to"]
        block.update(start_ms=begin, end_ms=end)
        if "visual" in block and ("asr" in block or not stt):
            continue
        if "visual" not in block:
            img = await asyncio.to_thread(make_sheet, folder, rows, start)
            provider = cfg["bili_vision_provider"]
            prompt = f"输出严格 JSON，字幕内部用中文引号，格号{start + 1}至{start + len(segment)}。按图编号返回。"
            system = guide("style_bili_visual")
            started = time.monotonic()
            seconds = max(10, min(600, int(cfg["bili_visual_timeout"])))
            with Guard("visual", provider, 3400):
                async with asyncio.timeout(seconds + 2):
                    if provider.startswith("xiaomi/"):
                        import base64

                        model = await ctx.provider_manager.get_provider_by_id(provider)
                        content = "data:image/jpeg;base64," + base64.b64encode(
                            await asyncio.to_thread(Path(img).read_bytes)
                        ).decode("ascii")
                        result = await model.client.with_options(
                            max_retries=0, timeout=seconds
                        ).chat.completions.create(
                            model=provider.split("/", 1)[1],
                            messages=[
                                {"role": "system", "content": system},
                                {
                                    "role": "user",
                                    "content": [
                                        {"type": "text", "text": prompt},
                                        {
                                            "type": "image_url",
                                            "image_url": {"url": content},
                                        },
                                    ],
                                },
                            ],
                            max_completion_tokens=1800,
                            extra_body={"thinking": {"type": "disabled"}},
                        )
                        text = result.choices[0].message.content
                        if result.usage:
                            block["usage"] = [
                                result.usage.prompt_tokens,
                                result.usage.completion_tokens,
                            ]
                    else:
                        response = await ctx.llm_generate(
                            chat_provider_id=provider,
                            system_prompt=system,
                            prompt=prompt,
                            image_urls=[img],
                            tools=None,
                        )
                        text = response.completion_text
                    record(
                        "visual",
                        provider,
                        time.monotonic() - started,
                        result if provider.startswith("xiaomi/") else response,
                    )
                    text = (text or "").strip()
                    try:
                        parsed = _model_json(text, 8000)
                    except (TypeError, ValueError):
                        try:
                            parsed = json.JSONDecoder(strict=False).raw_decode(
                                text[text.index("{") :]
                            )[0]
                        except (TypeError, ValueError):
                            parsed = None
            block.pop("visual_incomplete", None)
            if (
                not isinstance(parsed, dict)
                or not isinstance(parsed.get("字幕"), dict)
                or not isinstance(parsed.get("场景"), str)
                or not parsed["场景"].strip()
            ):
                block["visual_incomplete"] = True
                parsed = {"字幕": {}, "场景": "未知（画面识别待核）", "广告": []}
                logger.info(
                    f"合集画面 {start + 1} 起缺少可靠识别，保留原视频、时间轴和音轨"
                )
            block.update(
                visual=clean(parsed["场景"], 360),
                ocr={
                    str(k): clean(v)
                    for k, v in parsed["字幕"].items()
                    if str(k).isdigit()
                    and start < int(k) <= start + len(segment)
                    and isinstance(v, str)
                },
                ads=[
                    int(v)
                    for v in (
                        parsed.get("广告")
                        if isinstance(parsed.get("广告"), list)
                        else []
                    )
                    if str(v).isdigit() and start < int(v) <= start + len(segment)
                ],
            )
            dump(parts, evidence)
        if stt and "asr" not in block:
            audio = folder / "check.wav"
            await process(
                "-ss",
                begin / 1000,
                "-i",
                file,
                "-t",
                max(1, (end - begin) / 1000),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                audio,
            )
            try:
                started = time.monotonic()
                with Guard("asr", pid, seconds=(end - begin) / 1000):
                    block["asr"] = clean(
                        await asyncio.wait_for(
                            stt.get_text(str(audio)),
                            max(10, min(600, int(cfg["bili_asr_timeout"]))),
                        ),
                        1300,
                    )
                    record(
                        "asr",
                        pid,
                        time.monotonic() - started,
                        audio=(end - begin) / 1000,
                    )
                block.pop("asr_error", None)
            except BudgetWait:
                raise
            except Exception as e:
                block["asr_error"] = type(e).__name__
        dump(parts, evidence)
        await asyncio.sleep(1)
    return evidence


def assemble(data, evidence):
    rows = []
    for j, t in enumerate(data["rows"]):
        block = evidence[str(j // 20 * 20)]
        ocr = block["ocr"].get(str(j + 1), "")
        rows.append(
            {
                "index": j + 1,
                "start_ms": t["from"],
                "end_ms": t["to"],
                "speaker": "未知",
                "text": t["text"],
                "hard": ocr,
                "ad": j + 1 in block["ads"],
                "check": not ocr
                or _comparison_text(ocr) != _comparison_text(t["text"]),
            }
        )
    return rows


def public_lines(rows):
    return "\n".join(
        f"{r['index']}@{r['start_ms']} "
        + ("〔广告〕" if r["ad"] else f"{r['text']} | {r['hard']}")
        for r in rows
    )


def clip_source(job):
    variants = []
    lines = []
    for cue in job["dialogue"]:
        text = cue["hard"] or cue["text"]
        if text and (not lines or lines[-1] != text):
            lines.append(text)
        alt = cue.get("text") or ""
        if (cue.get("hard") and alt and not cue.get("ad") and not _SUSPECT.search(alt)
                and _comparison_text(alt) != _comparison_text(text)):
            pair = [len(lines), clean(alt, 120)]
            if pair[1] and pair not in variants:
                variants.append(pair)
    kind = job.get("kind", "dialogue")
    if kind == "comment":
        lines.append("视频标题：" + job["title"])
    lines.extend(
        ("观众热评：" if kind == "comment" else "观众弹幕补刀：") + t
        for t in job.get("reaction", [])
    )
    return dict(
        origin=kind,
        subtitle_variants=variants,
        topic=job["topic"],
        title=job["title"],
        excerpt=" / ".join(lines),
        lines=lines,
        nearby=job.get("nearby", []),
        visual=job["visual"],
        insight=job["insight"],
        targets=job["targets"],
    )


def overlaps(job, prior, cfg):
    if job["fingerprint"] == prior["fingerprint"]:
        return True
    if not cfg.get("bili_near_dedupe", True):
        return False
    ms = min(job["end_ms"], prior["end_ms"]) - max(job["start_ms"], prior["start_ms"])
    shorter = min(x["end_ms"] - x["start_ms"] for x in (job, prior))
    if (
        ms <= 0
        or shorter <= 0
        or ms * 100
        < shorter * max(1, min(100, int(cfg.get("bili_overlap_percent", 85))))
    ):
        return False
    from difflib import SequenceMatcher

    def lines(x):
        return [
            _comparison_text(t["hard"] or t["text"])
            for t in x["dialogue"]
            if t["hard"] or t["text"]
        ]

    left, right = lines(job), lines(prior)
    if (
        not left
        or not right
        or left[-1] != right[-1]
        or set(job["targets"]) != set(prior["targets"])
    ):
        return False
    threshold = max(1, min(100, int(cfg.get("bili_similarity_percent", 95)))) / 100

    def similar(a, b):
        return bool(
            a
            and b
            and (
                a == b
                or SequenceMatcher(None, a, b, autojunk=False).ratio() >= threshold
            )
        )

    return similar("".join(left), "".join(right)) and similar(
        _comparison_text(job["insight"]), _comparison_text(prior["insight"])
    )


def choose(data, rows, evidence, selected, cfg):
    if not isinstance(selected, list):
        raise ValueError("expected list")
    jobs = []
    for proposal in selected:
        if not isinstance(proposal, dict):
            continue
        a, b = proposal.get("first"), proposal.get("last")
        if type(a) is not int or type(b) is not int or not 1 <= a <= b <= len(rows):
            continue
        clip = rows[a - 1 : b]
        if any(
            evidence[str(k)].get("visual_incomplete")
            for k in range((a - 1) // 20 * 20, (b - 1) // 20 * 20 + 1, 20)
        ):
            continue
        if any(x["ad"] for x in clip) or any(
            re.search(
                r"手机涨价|低价专区|二手价|商单|换手机|购机|手机不贵|二手推荐|广告植入",
                str(proposal.get(k, "")),
            )
            for k in ("topic", "insight")
        ):
            continue
        targets = proposal.get("targets")
        if (
            not isinstance(targets, list)
            or not targets
            or not all(isinstance(x, str) and x in ALLOWED for x in targets)
        ):
            continue
        insight = clean(proposal.get("insight"), 130)
        topic = clean(proposal.get("topic"), 48)
        if not insight or not topic or _SUSPECT.search(insight + topic):
            continue
        lines = [x["hard"] or x["text"] for x in clip if x["hard"] or x["text"]]
        if not lines or _SUSPECT.search("".join(lines)):
            continue
        one = len(set(lines)) == 1
        if one and (
            not cfg.get("bili_single_line", True)
            or len(lines[0].strip()) < max(1, int(cfg.get("bili_single_min_chars", 1)))
        ):
            continue
        context = " ".join(
            evidence[str(k)]["visual"]
            for k in range((a - 1) // 20 * 20, (b - 1) // 20 * 20 + 1, 20)
        )
        padding = max(0, min(8, int(cfg.get("bili_single_context", 2)))) if one else 0
        nearby = []
        for r in rows[max(0, a - 1 - padding) : a - 1] + rows[b : b + padding]:
            cue = r["hard"] or r["text"]
            if cue and not r.get("ad") and not _SUSPECT.search(cue):
                nearby.append(["前" if r["index"] < a else "后", cue[:180]])
        # Clip identity includes the proposed mechanism. A timestamp is a playback link, not a primary key.
        identity = [
            data["bvid"],
            data["cid"],
            clip[0]["start_ms"],
            clip[-1]["end_ms"],
            lines,
            insight,
            sorted(set(targets)),
        ]
        fp = hashlib.sha256(
            json.dumps(identity, ensure_ascii=False).encode()
        ).hexdigest()
        start = clip[0]["start_ms"]
        candidate = dict(
            source_id=data["bvid"],
            kind="dialogue",
            cid=data["cid"],
            author="视频作者",
            title=data["title"],
            start_ms=start,
            end_ms=clip[-1]["end_ms"],
            dialogue=clip,
            visual=context,
            topic=topic,
            targets=targets,
            insight=insight,
            fingerprint=fp,
            nearby=nearby,
            url=link(data["bvid"], data.get("page", 1), start // 1000)
            + "#clip-"
            + fp[:20],
        )
        if not any(overlaps(candidate, prev, cfg) for prev in jobs):
            jobs.append(candidate)
    return jobs


async def read_comments(api, vid, cfg):
    """Read in like order, using only the selected client's credentials and rate limits."""
    limit = max(0, min(1000, int(cfg.get("bili_comment_limit", 50))))
    pages = max(1, min(100, int(cfg.get("bili_comment_pages", 5))))
    minimum = max(1, min(20, int(cfg.get("bili_comment_min_chars", 2))))
    gap = max(300, min(30000, int(cfg.get("bili_comment_gap_ms", 1500)))) / 1000
    texts = []
    pictures = []
    seen = set()
    messages = set()
    if not limit:
        return texts, pictures, 0, "disabled"
    for number in range(1, pages + 1):
        if number > 1:
            await asyncio.sleep(gap)
        if hasattr(api, "comment_page"):
            page = await api.comment_page(vid, number)
        else:
            if not vid.aid:
                raise ValueError("missing video id")
            response = await api._get_json(
                "/x/v2/reply",
                dict(type=1, oid=vid.aid, sort=2, ps=20, pn=number),
                referer=vid.link,
            )
            page = response.get("data")
        if not isinstance(page, dict) or "replies" not in page:
            raise ValueError("invalid comment page")
        replies = page.get("replies") or []
        if not isinstance(replies, list):
            raise ValueError("invalid replies")
        extra = []
        if number == 1:
            top = page.get("top")
            if isinstance(top, list):
                extra.extend(top)
            elif isinstance(top, dict):
                extra.append(top)
            extra.append((page.get("upper") or {}).get("top"))
        before = len(seen)
        for row in extra + replies:
            if not isinstance(row, dict):
                continue
            content = row.get("content") or {}
            msg = clean(content.get("message"), 300)
            code = str(row.get("rpid_str") or row.get("rpid") or msg)
            if not code or code in seen:
                continue
            seen.add(code)
            for pic in content.get("pictures") or []:
                if isinstance(pic, dict) and pic.get("img_src") and len(pictures) < 8:
                    pictures.append(pic["img_src"])
            if len(msg) < minimum or _SUSPECT.search(msg) or msg in messages:
                continue
            texts.append(msg)
            messages.add(msg)
            if len(texts) >= limit:
                return texts, pictures, number, "limit"
        if not replies:
            return texts, pictures, number, "end"
        if len(seen) == before:
            return texts, pictures, number, "repeat"
        info = page.get("page") or {}
        if (
            info.get("size")
            and info.get("count") is not None
            and number * int(info["size"]) >= int(info["count"])
        ):
            return texts, pictures, number, "end"
    return texts, pictures, pages, "pages"


async def audience(api, folder, data, plugin):
    from xml.etree import ElementTree as ET

    path = folder / "audience.json"
    if path.exists():
        return load(path)
    rawpath = folder / "danmaku.json"
    if not rawpath.exists():
        xml = await api._get_text(
            f"https://comment.bilibili.com/{int(data['cid'])}.xml"
        )
        if len(xml) > 12000000 or "<!ENTITY" in xml:
            raise ValueError("bad xml")
        root = ET.fromstring(xml)
        if root.tag != "i" or root.findtext("chatid", str(data["cid"])) != str(
            data["cid"]
        ):
            raise ValueError("invalid danmaku response")
        nodes = root.iter("d")
        items = []
        for node in nodes:
            raw = node.get("p", "").partition(",")[0]
            if not re.fullmatch(r"\d{1,5}(?:\.\d+)?", raw):
                continue
            items.append([round(float(raw) * 1000), str(node.text or "")])
        items.sort(key=lambda x: x[0])
        if not items and (root.find("chatid") is None or root.find("d") is not None):
            raise ValueError("unverified danmaku response")
        dump(rawpath, items)
    items = load(rawpath)
    seen = set()
    notes = []
    for ms, raw in items:
        text = clean(raw, 48)
        key = _comparison_text(text)
        if (
            not 0 <= ms < data["duration"] * 1000
            or len(key) < 3
            or key in seen
            or _SUSPECT.search(text)
            or len(set(key)) < 2
        ):
            continue
        seen.add(key)
        notes.append([ms, text])
    cfg = plugin.config
    if int(cfg.get("bili_comment_limit", 50)) > 0:
        vid = await api.video_info(data["bvid"])
        if vid.bvid != data["bvid"] or vid.cid != data["cid"]:
            raise ValueError("unexpected comment source")
        comments, pictures, pages, stop = await read_comments(api, vid, cfg)
    else:
        comments, pictures, pages, stop = [], [], 0, "disabled"
    output = {
        "danmaku": notes,
        "count": len(items),
        "comments": comments,
        "comment_pages": pages,
        "comment_stop": stop,
    }
    if pictures:
        from .vision import observe

        output["comment_visual"] = await observe(
            plugin, "bilibili", data["bvid"], pictures
        )
    dump(path, output)
    return output


def missing_sources(rows, evidence, dm, need_asr):
    missing = []

    if not any(row["text"] or row["hard"] for row in rows) and not any(
        x.get("asr") for x in evidence.values()
    ):
        missing.append("subtitles")
    if any(
        x.get("visual_incomplete") or not x.get("visual") for x in evidence.values()
    ):
        missing.append("visual")
    # An empty transcript can be a silent scene. Never accept a failed request.
    if need_asr and (
        any("asr" not in x or x.get("asr_error") for x in evidence.values())
        or not any(x.get("asr") for x in evidence.values())
    ):
        missing.append("asr")
    return missing


def align_archive(folder, data, rows, evidence, need_asr):
    from bisect import bisect_left

    dm = load(folder / "danmaku.json")
    stamps = [x[0] for x in dm]
    for i, r in enumerate(rows):
        # Keep exact DM timestamps. Each belongs to the preceding cue until the next starts.
        start = r["start_ms"]
        until = (
            rows[i + 1]["start_ms"] if i + 1 < len(rows) else data["duration"] * 1000
        )
        block = i // 20 * 20
        r.update(
            frame_ms=int((start + r["end_ms"]) / 1000) * 500,
            asr_block=block,
            danmaku_range=[
                bisect_left(stamps, start) if i else 0,
                bisect_left(stamps, until) if i + 1 < len(rows) else len(dm),
            ],
        )
    dump(folder / "aligned.json", rows)
    manifest = {
        "bvid": data["bvid"],
        "cid": data["cid"],
        "season": data["season"],
        "duration_sec": data["duration"],
        "media": "input.mp4",
        "audio": "input.mp4#a:0",
        "video": "input.mp4#v:0",
        "subtitles": "timeline.json",
        "speech_and_frames": "evidence.json",
        "timebase": "ms",
        "danmaku": "danmaku.json",
        "danmaku_count": len(dm),
        "danmaku_verified": True,
        "index": "aligned.json",
        "danmaku_range": "zero-based half-open; use exact timestamp for playback",
        "audience": "audience.json",
        "speech_blocks": sum(bool(e.get("asr")) for e in evidence.values()),
    }
    manifest["missing"] = missing_sources(rows, evidence, dm, need_asr)
    dump(folder / "manifest.json", manifest)
    from .course_media import index_video

    index_video(folder, data, rows, evidence, dm)
    return manifest["missing"]


def reviewed_rows(rows, evidence):
    # Treat a visual ad tag as a hint. Require corroboration in the scene or dialogue.
    commercial = re.compile(
        "赞助|商城|推广|广告|优惠|促销|折扣|领券|下单|到手价|爱回收|购物车|满减|限时|购买链接"
    )
    rows = [dict(r) for r in rows]
    for row in rows:
        k = row["asr_block"]
        if row["ad"] and not commercial.search(
            evidence[str(k)]["visual"] + row["hard"] + row["text"]
        ):
            row["ad"] = False
        if commercial.search(row["hard"] + row["text"]):
            row["ad"] = True
    marked = [i for i, r in enumerate(rows) if r["ad"]]
    for i, j in zip(marked, marked[1:]):
        if j - i <= 6:
            for r in rows[i + 1 : j]:
                r["ad"] = True
    return rows


async def plan_scenes(ctx, pid, guide, folder, data, rows, evidence, cfg, previous=()):
    split = cfg["bili_split"]
    rows = reviewed_rows(rows, evidence)
    jobs = []
    cache = folder / "scene-plans.json"
    plans = load(cache)

    async def segment(a, b):
        # Windows overlap across scene cuts. Subdivide on truncated model output.
        lo, hi = max(0, a - 6), min(len(rows), b + 6)
        window = rows[lo:hi]
        raw = {
            "允许单格独立笑点": bool(cfg["bili_single_line"]),
            "本段合法格号范围": [lo + 1, hi],
            "片名": data["title"],
            "逐格AI及硬字幕（格号@起始毫秒）": public_lines(window),
            "场景与音轨": [
                {
                    "起格": k + 1,
                    "场景": evidence[str(k)]["visual"],
                    "音轨": evidence[str(k)].get("asr", "未知"),
                }
                for k in range(lo // 20 * 20, hi, 20)
            ],
        }
        if previous:
            raw["已处理片段，仅用于排重"] = [
                [x["dialogue"][0]["index"], x["dialogue"][-1]["index"], x["insight"]]
                for x in previous
                if x["dialogue"]
                and x["dialogue"][0]["index"] <= hi
                and x["dialogue"][-1]["index"] > lo
            ]
        key = f"{a}-{b}"
        if plans.get(key) == "split":
            mid = (a + b) // 2
            await segment(a, mid)
            await segment(mid, b)
            return
        if key not in plans:
            from .learning_config import generate

            try:
                text = await generate(ctx, pid, guide("style_bili_decide"), raw)
            except Exception as exc:
                if (
                    "timeout" not in type(exc).__name__.lower()
                    or b - a <= 12
                    or not split
                ):
                    raise
                text = "split"
            try:
                selected = json.loads(
                    re.sub(r"^\x60{3}(?:json)?\s*|\s*\x60{3}$", "", text, flags=re.I)
                )
                if not isinstance(selected, list) or (
                    selected
                    and not any(
                        isinstance(x, dict) and "first" in x and "targets" in x
                        for x in selected
                    )
                ):
                    raise ValueError("invalid clip list")
                if (
                    split
                    and not previous
                    and not selected
                    and b - a > 36
                    and any(not r["ad"] for r in rows[a:b])
                ):
                    raise ValueError("check shorter scenes")
            except ValueError:
                if b - a <= 12 or not split:
                    raise
                plans[key] = "split"
                dump(cache, plans)
                mid = (a + b) // 2
                await segment(a, mid)
                await segment(mid, b)
                return
            plans[key] = selected
            dump(cache, plans)
        for prop in plans[key]:
            if not isinstance(prop, dict):
                continue
            first, last = prop.get("first"), prop.get("last")
            if (
                type(first) is not int
                or type(last) is not int
                or not lo < first <= last <= hi
            ):
                continue
            for j in choose(data, rows, evidence, [prop], cfg):
                if any(overlaps(j, old, cfg) for old in jobs):
                    continue
                jobs.append(j)

    for a in range(0, len(rows), 40):
        await segment(a, min(len(rows), a + 40))
    return jobs


class Archive:
    def __init__(self, plugin, scope, item):
        self.plugin = plugin
        self.arc = plugin.zhihu_archive
        self.bvs = [item["bv"]]
        self.up = int(item.get("uid") or 0)
        self.season = 0
        self.page = item["page"]
        self.key = ident(item["bv"], self.page)
        self.folder = owner_dir(plugin.catalog.directory, scope)
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.file = self.folder / "index.json"
        self.index = load(self.file)

    async def read(self, api, bvid, state):
        if bvid not in self.bvs:
            raise ValueError("scope")
        self.index[self.key] = state
        folder = self.folder / self.key
        if folder.is_symlink():
            raise ValueError("invalid video folder")
        cfg = self.plugin.config
        if not cfg.get("bili_audio_provider") or not cfg.get("bili_vision_provider"):
            raise ValueError("请配置语音转写和视频视觉模型")
        state.setdefault("start", int(time.time()))
        state.update(
            stage="source",
            status="working",
            revision=6,
            queued=False,
            key=self.key,
            bv=bvid,
            page=self.page,
        )
        dump(self.file, self.index)
        data = await prepare(api, bvid, folder, self)
        viewers = await audience(api, folder, data, self.plugin)
        state.update(
            comment_pages=viewers.get("comment_pages"),
            comment_stop=viewers.get("comment_stop"),
        )
        state["title"] = data["title"]
        state["duration"] = data["duration"]
        state.update(
            stage="scene",
            cid=data["cid"],
            subtitles=len(data["raw"]),
            danmaku=viewers["count"],
            comments=len(viewers["comments"]),
        )
        dump(self.file, self.index)
        from .learning_config import instructions

        def guide(key):
            return (
                instructions(self.plugin.context, self.plugin.config, key)
                if key != "style_bili_visual"
                else self.plugin.config[key]
            )

        evidence = await enrich(self.plugin, folder, data, guide)
        rows = assemble(data, evidence)
        missing = await asyncio.to_thread(
            align_archive,
            folder,
            data,
            rows,
            evidence,
            bool(self.plugin.config.get("bili_audio_provider", "")),
        )
        state.update(
            stage="select",
            ocr=sum(bool(x["hard"]) for x in rows),
            frames=len(rows),
            audio=sum(bool(x.get("asr")) for x in evidence.values()),
            blocks=len(evidence),
            unverified=sum(bool(x.get("visual_incomplete")) for x in evidence.values()),
        )
        dump(self.file, self.index)
        state["missing"] = missing
        dump(self.file, self.index)
        if missing:
            state["stage"] = "incomplete"
            # Retry only recoverable recognition errors, keeping successful blocks.
            if any(
                x.get("asr_error") or x.get("visual_incomplete")
                for x in evidence.values()
            ):
                raise ValueError("incomplete recognition")
            state["status"] = "held"
            dump(self.file, self.index)
            return
        groups = self.arc.public_targets()
        ctx = self.plugin.context
        pid = await self.arc._learning_provider(
            "bili_planner_provider",
            groups,
            self.plugin.config["zhihu_learning_platform_id"],
        )
        from .audience_study import extract

        groups = await asyncio.gather(
            plan_scenes(ctx, pid, guide, folder, data, rows, evidence, cfg),
            extract(
                self.plugin, folder, data, rows, evidence, viewers, guide, "danmaku"
            ),
            extract(
                self.plugin, folder, data, rows, evidence, viewers, guide, "comment"
            ),
            return_exceptions=True,
        )
        for group in groups:
            if isinstance(group, BaseException):
                raise group
        jobs = list({x["fingerprint"]: x for group in groups for x in group}.values())
        dump(folder / "candidates.json", jobs)
        state.update(
            status="ready", stage="archive", candidates=len(jobs), done=int(time.time())
        )
        state.pop("error", None)
        dump(self.file, self.index)
        for f in [
            *folder.glob("shot-*.jpg"),
            folder / "check.wav",
            folder / "timeline.jpg",
        ]:
            f.unlink(missing_ok=True)
        logger.info(f"合集 {bvid} 已分析 {len(rows)} 个时间点，入池候选 {len(jobs)}")
