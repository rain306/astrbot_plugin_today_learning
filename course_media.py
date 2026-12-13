"""Look up scene evidence without publishing it as a learned style."""

import base64
import hashlib
import io
import json
import re
import subprocess
import tempfile
from pathlib import Path

from .catalog import _atomic_text
from .clip_library import norm
from .video_store import link

BV = re.compile(r"BV[a-zA-Z0-9]{10}", re.I)
MARK = re.compile(r"B站语料", re.I)


def stamp(ms):
    return f"{ms // 60000:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def quote(s):
    return (
        re.sub(r"[\r\n]+", " ", str(s))
        .replace("<", "＜")
        .replace(">", "＞")
        .replace("[", "［")
    )


def embedded_frames(folder, rows):
    from PIL import Image

    # A midpoint still per speech segment. Keep the source aspect ratio.
    frames = {}
    for start in range(0, len(rows), 20):
        group = rows[start : start + 20]
        cue = group[len(group) // 2]
        frames[start] = cue["frame_ms"]
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        pattern = Path(tmp) / "%05d.jpg"
        nums = sorted(set(t // 500 for t in frames.values()))
        select = "+".join("eq(n\\," + str(n) + ")" for n in nums)
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-threads",
                "1",
                "-filter_threads",
                "1",
                "-i",
                str(folder / "input.mp4"),
                "-an",
                "-vf",
                "fps=2,select=" + select + ",scale=400:-2",
                "-vsync",
                "0",
                "-q:v",
                "5",
                str(pattern),
            ],
            timeout=120,
            check=True,
        )
        files = sorted(Path(tmp).glob("*.jpg"))
        if len(files) != len(nums):
            raise ValueError("incomplete stills")
        lookup = dict(zip(nums, files))
        for start, ms in frames.items():
            raw = lookup[ms // 500].read_bytes()
            with Image.open(io.BytesIO(raw)) as im:
                im.load()
            yield start, (stamp(ms), base64.b64encode(raw).decode("ascii"))


def index_video(folder, data, rows, evidence, dm):
    bid = data["bvid"]
    lines = [
        f"# {quote(data['title'])}",
        "",
        f"[原片]({link(bid, data.get('page', 1))}) · {bid}",
        "",
        "原片与观众发言分列。语音按段转写，画面按时间抽样，字幕可能存在识别差异。",
    ]
    images = dict(embedded_frames(folder, rows))
    entries = []
    for r in rows:
        ms, block = r["start_ms"], evidence[str(r["asr_block"])]
        lines.extend(
            ["", f"### [{stamp(ms)}]({link(bid, data.get('page', 1), ms // 1000)})"]
        )
        if r["index"] == r["asr_block"] + 1:
            at, b64 = images[r["asr_block"]]
            lines.extend(
                [
                    "",
                    f"**段落 {stamp(block['start_ms'])} – {stamp(block['end_ms'])}**",
                    "",
                    f"![画面 {at}](data:image/jpeg;base64,{b64})",
                    "",
                ]
            )
            lines.extend(
                [
                    f"- 本段画面　{quote(block['visual'])}",
                    f"- 本段转写　{quote(block.get('asr', ''))}",
                ]
            )
        lines.extend(
            [f"- B 站字幕　{quote(r['text'])}", f"- 画面字幕　{quote(r['hard'])}"]
        )
        part = dm[slice(*r["danmaku_range"])]
        for when, text in part:
            lines.append(f"- 弹幕 {stamp(when)}　{quote(text)}")
        terms = [r["text"], r["hard"], *(x[1] for x in part)]
        if r["index"] == r["asr_block"] + 1:
            terms.extend((block.get("asr", ""), block["visual"]))
        entries.append([ms, norm("｜".join(terms))])
    comments = load(folder / "audience.json")["comments"]
    lines.extend(["", "### 热评（无时间戳）", *["- " + quote(c) for c in comments]])
    lines.extend(["", "### B 站原始字幕轨"])
    for cue in data["raw"]:
        lines.append(
            f"- {stamp(round(1000 * cue['from']))} – {stamp(round(1000 * cue['to']))}　{quote(cue.get('content', ''))}"
        )
    _atomic_text(folder / "原片语料.md", "\n".join(lines) + "\n")
    _atomic_text(
        folder / "lookup.json", json.dumps([data["title"], entries], ensure_ascii=False)
    )
    md = (folder / "原片语料.md").read_bytes()
    if (
        md.decode().count("\n- 弹幕 ") != len(dm)
        or md.count(b"data:image/jpeg;base64,") != len(evidence)
        or md.decode().count("\n- 画面字幕") != len(rows)
        or md.decode().count("\n- 本段转写") != len(evidence)
        or load(folder / "lookup.json")[1] != entries
    ):
        raise ValueError("archive verification failed")
    manifest = load(folder / "manifest.json")
    manifest.update(
        download_bytes=(folder / "input.mp4").stat().st_size,
        markdown="原片语料.md",
        stills=len(images),
        indexed=len(rows),
        markdown_sha256=hashlib.sha256(md).hexdigest(),
    )
    _atomic_text(folder / "manifest.json", json.dumps(manifest, ensure_ascii=False))


def finish_media(folder, bid, entry, state, cleanup=True):
    """Only completed clip jobs, verified standalone archive and the original MP4."""
    from PIL import Image

    if (
        folder.is_symlink()
        or folder.name != entry.get("key", bid)
        or not re.fullmatch(r"BV[0-9A-Za-z]{10}(?:-p[1-9][0-9]{0,4})?", folder.name)
        or not re.fullmatch(r"season-[0-9]+|[a-f0-9]{32}", folder.parent.name)
        or entry.get("status") != "ready"
        or not entry.get("queued")
        or entry.get("missing")
    ):
        return None
    jobs = load(folder / "candidates.json")
    if not isinstance(jobs, list) or len(jobs) != entry.get("candidates"):
        return None
    completed = {
        "duplicate_source",
        "duplicate_method",
        "screen_rejected",
        "blind_rejected",
        "processed",
        "filtered",
        "archive",
        "transfer_rejected",
    }
    by_fp = {
        j.get("fingerprint"): j
        for j in state.values()
        if j.get("platform") == "bili" and j.get("fingerprint")
    }
    for item in jobs:
        job = state.get(item.get("job_key", item["url"])) or by_fp.get(
            item["fingerprint"], {}
        )
        if (
            item["source_id"] != bid
            or job.get("platform") != "bili"
            or job.get("fingerprint") != item["fingerprint"]
            or job.get("status") not in completed
        ):
            return None
        if job["status"] in ("duplicate_source", "duplicate_method"):
            stage = "pre" if job["status"] == "duplicate_source" else "adopt"
            receipt = job.get("dedup", {}).get(stage, {})
            if not receipt.get("duplicate") or not receipt.get("match"):
                return None
        if job["status"] == "processed" and (
            not job.get("blind_passed")
            or not job.get("groups")
            or not all(
                results.get("style_adoption") or results.get("memory_id")
                for results in job["groups"].values()
            )
        ):
            return None
    manifest = load(folder / "manifest.json")
    if (
        manifest["bvid"] != bid
        or manifest.get("cid") != entry.get("cid")
        or manifest.get("missing")
    ):
        return None
    md = (folder / "原片语料.md").read_bytes()
    if hashlib.sha256(md).hexdigest() != manifest.get("markdown_sha256"):
        return None
    doc = md.decode()
    frames = re.findall(r"data:image/jpeg;base64,([a-zA-Z0-9+/=]+)", doc)
    rows = load(folder / "aligned.json")
    raw = load(folder / "timeline.json")["raw"]
    evidence = load(folder / "evidence.json")
    dm = load(folder / "danmaku.json")
    index = load(folder / "lookup.json")[1]
    if not (
        len(index) == len(rows) == entry["frames"] == manifest["indexed"] > 0
        and len(dm) == manifest["danmaku_count"] == entry["danmaku"]
        and (dm or manifest.get("danmaku_verified"))
        and len(evidence) == len(frames) == manifest["stills"] == entry["blocks"] > 0
        and len(raw) == entry["subtitles"]
        and all(
            "asr" in b
            and b.get("visual")
            and not b.get("asr_error")
            and not b.get("visual_incomplete")
            for b in evidence.values()
        )
        and any(b["asr"] for b in evidence.values())
        and all(t == r["start_ms"] for (t, _), r in zip(index, rows))
        and doc.count("\n- 弹幕 ") == len(dm)
        and doc.count("\n- 画面字幕") == len(rows)
        and doc.count("\n- 本段转写") == len(evidence)
        and all(quote(x["content"]) in doc for x in raw)
        and all(
            quote(b["asr"]) in doc and quote(b["visual"]) in doc
            for b in evidence.values()
        )
        and all(quote(r["hard"]) in doc for r in rows)
        and all(quote(v) in doc for v in load(folder / "audience.json")["comments"])
        and [line for line in doc.splitlines() if line.startswith("- 弹幕 ")]
        == [f"- 弹幕 {stamp(t)}　{quote(text)}" for t, text in dm]
    ):
        return None
    for frame in frames:
        with Image.open(io.BytesIO(base64.b64decode(frame, validate=True))) as im:
            im.load()
    path = folder / "input.mp4"
    if path.is_symlink():
        return None
    if not path.exists() and manifest.get("released_bytes"):
        return manifest["released_bytes"]
    if not path.is_file() or path.stat().st_size != manifest.get("download_bytes"):
        return None
    size = path.stat().st_size
    if not cleanup:
        return size
    manifest.update(media=None, audio=None, video=None, released_bytes=size)
    _atomic_text(folder / "manifest.json", json.dumps(manifest, ensure_ascii=False))
    path.unlink()
    return size
