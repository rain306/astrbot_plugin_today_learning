"""Reprice historical token intensity by stage using the active routes."""

import statistics

from .learning_config import choose
from .pricing import resolve, table, valley
from .public_voice import scope
from .video_store import archives, estimate, read
from .wide_screen import route

# Illustrative input/output per minute for media/extraction; per candidate for review.
REF = {
    "visual": (3500, 1700),
    "asr": (0, 0),
    "planner": (4000, 900),
    "comment": (450, 150),
    "danmaku": (6200, 3300),
    "screen": (1050, 175),
    "distill": (1100, 230),
    "example": (1070, 100),
    "exam": (1200, 330),
    "reply": (2425, 595),
    "judge": (3960, 640),
    "retest": (50, 6),
    "verify": (290, 73),
    "creative": (130, 42),
    "dedup": (400, 60),
}
TIME = {"visual", "asr", "planner", "danmaku", "comment"}


def role(k):
    name = k.split("|")[0].removeprefix("bili_").removesuffix("_provider")
    return "screen" if name == "wide" else name


def profile(data, minutes, n):
    result = {}
    for key, row in data.items():
        r = role(key)
        if r not in REF or row.get("unknown"):
            continue
        unit = minutes if r in TIME else n
        if not unit:
            continue
        a = result.setdefault(r, [0.0, 0.0, 0.0, 0.0])
        for i, k in enumerate(["input", "output", "cached", "audio"]):
            a[i] += row.get(k, 0) / unit
    return result


def histories(p):
    root = p.catalog.directory
    sid = scope(p.config)
    result = []
    for key, f, meta in archives(root, sid):
        file = f / "timeline.json"
        if not file.is_file():
            continue
        doc = read(file)
        sec = doc.get("duration", 0)
        if not sec:
            continue
        for sup in (False, True):
            path = f / "supplement" if sup else f
            usage = read(path / "usage.json")
            if not usage:
                continue
            if sup:
                batch = read(f.parent / "supplement.json")
                if batch.get("owner") != sid:
                    continue
                info = batch.get("progress", {}).get(key, {})
                n = info.get("kept", 0)
                complete = bool(info.get("done"))
            else:
                n = meta.get("candidates", 0)
                complete = bool(
                    meta.get("verified")
                    or (
                        f.parent.name.startswith("season-")
                        and read(f.parent / "resume.json").get("learning_done")
                    )
                )
            if not complete:
                continue
            costs = estimate(usage, p.config)
            result.append(
                dict(
                    key=key + ("-supp" if sup else ""),
                    title=doc.get("title", key),
                    sec=sec,
                    n=n,
                    supplement=sup,
                    usage=profile(usage, sec / 60, n),
                    total=costs["yuan"],
                    unknown=costs["unknown"],
                )
            )
    return result


def forecast(p):
    cfg = p.config
    sid = scope(cfg)
    hist = histories(p) if sid else []
    if scope(cfg) != sid:
        raise ValueError
    runs = [r for r in hist if not r["supplement"]] or hist
    all_rates, _ = table(cfg)

    def resolve_route(k):
        if k == "asr":
            return cfg.get("bili_audio_provider")
        if k == "visual":
            return cfg.get("bili_vision_provider")
        if k == "screen" or k == "dedup" and not cfg.get("dedup_provider"):
            t = route(cfg)
        else:
            t = choose(
                cfg, "dedup_provider" if k == "dedup" else "bili_" + k + "_provider"
            )
        return t.override or t.provider

    prices = {}
    for k in REF:
        if k == "dedup" and not (cfg.get("dedup_pre") or cfg.get("dedup_adopt")):
            continue
        try:
            pid = resolve_route(k) or ""
        except ValueError:
            pid = ""
        name = resolve(pid, cfg, all_rates) if pid else ""
        prices[k] = (pid, name)

    def summarize(batch):
        cost = []
        for k, (pid, name) in prices.items():
            values = [r["usage"][k] for r in batch if k in r["usage"]]
            # Supplement runs have no media stage. Never count missing stages as free.
            x, y, c, t = (
                [statistics.median(a) for a in zip(*values)]
                if values
                else [*REF[k], 0, 60 if k == "asr" else 0]
            )
            rate, src = all_rates.get(name, ([], ""))
            v = None
            if len(rate) == 1 and k == "asr":
                v = t * rate[0] / 3600
            if len(rate) >= 2 and k != "asr":
                hit = min(c, x) if len(rate) == 3 else 0
                v = ((x - hit) * rate[0] + y * rate[1] + hit * rate[-1]) / 1e6
                if src.startswith("国内官方") and valley(cfg):
                    v *= 0.5
            cost.append(
                dict(
                    role=k,
                    pid=pid,
                    unit="minute" if k in TIME else "candidate",
                    cost=v,
                    samples=len(values),
                )
            )
        density = [r["n"] * 60 / r["sec"] for r in batch if r["sec"] and r["n"]]
        return dict(lines=cost, density=statistics.median(density) if density else 10)

    return dict(
        default=summarize([]),
        personal=summarize(runs),
        count=len(runs),
        only_supp=bool(runs and runs[0]["supplement"]),
        samples=[
            dict(
                **{k: v for k, v in r.items() if k != "usage"},
                projection=summarize([r]),
            )
            for r in hist[:60]
        ],
    )
