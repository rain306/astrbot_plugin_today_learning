"""Video workspaces, archived sources and per-request metering."""

import hashlib
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .catalog import _atomic_text

current = ContextVar("video_job", default=None)


def read(path):
    return json.loads(path.read_text("utf8")) if path.exists() else {}


def write(path, value):
    _atomic_text(path, json.dumps(value, ensure_ascii=False))


def owner_dir(base, owner):
    if not re.fullmatch("persona:[0-9a-f]{32}", owner):
        raise ValueError("scope")
    return base / "video-library" / owner[8:]


def roots(base, owner):
    if not owner:
        return
    yield owner_dir(base, owner)
    for root in base.glob("season-*"):
        if (
            re.fullmatch(r"season-[0-9]+", root.name)
            and not root.is_symlink()
            and read(root / "resume.json").get("owner") == owner
        ):
            yield root


def archives(base, owner):
    for root in roots(base, owner):
        for key, item in read(root / "index.json").items():
            if not re.fullmatch(r"BV[0-9A-Za-z]{10}(?:-p[1-9][0-9]{0,4})?", key):
                continue
            f = root / key
            if f.is_symlink() or item.get("status") != "ready":
                continue
            yield key, f, item


def ident(bv, page):
    return bv if page == 1 else f"{bv}-p{page}"


def link(bv, page, at=None):
    s = "https://www.bilibili.com/video/" + bv + "/"
    args = ([f"p={page}"] if page > 1 else []) + ([f"t={at}"] if at is not None else [])
    return s + ("?" + "&".join(args) if args else "")


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


@contextmanager
def measure(folder, cfg):
    tok = current.set((folder, cfg))
    try:
        yield
    finally:
        current.reset(tok)


def field(o, k):
    return o.get(k) if isinstance(o, dict) else getattr(o, k, None)


def record(role, pid, seconds, result=None, audio=0):
    job = current.get()
    if not job:
        return
    file = job[0] / "usage.json"
    data = read(file)
    row = dict(count=0, seconds=0, input=0, output=0, audio=0, unknown=0)
    row["seconds"] = round(row["seconds"] + seconds, 3)
    row["count"] += 1
    usage = field(field(result, "raw_completion"), "usage") or field(result, "usage")
    if audio:
        row["audio"] += audio
    elif usage is not None:
        for name, k in [("input", "prompt_tokens"), ("output", "completion_tokens")]:
            value = field(usage, k)
            if value is None:
                value = field(usage, name + "_tokens")
            if value is None:
                row["unknown"] += 1
                break
            row[name] += int(value)
    else:
        row["unknown"] += 1
    if not audio:
        from .pricing import valley

        cached = (
            field(field(usage, "input_tokens_details"), "cached_tokens")
            or field(field(usage, "prompt_tokens_details"), "cached_tokens")
            or field(usage, "prompt_cache_hit_tokens")
            or 0
        )
        if isinstance(cached, int):
            row["cached"] = max(0, min(cached, row["input"]))
        if valley(job[1]):
            for key in ("input", "output", "cached"):
                row["off_" + key] = row.get(key, 0)

    def add(rows):
        dest = rows.setdefault(role + "|" + pid, {})
        for k, v in row.items():
            dest[k] = dest.get(k, 0) + v

    add(data)
    write(file, data)
    root = job[0].parent
    if job[0].name == "supplement" and job[1].get("_prices_path"):
        from .public_voice import scope

        root = owner_dir(Path(job[1]["_prices_path"]).parent, scope(job[1]))
        root.mkdir(exist_ok=True, parents=True)
    ledger = root / "daily-meter.json"
    today = billing_day()
    day = read(ledger)
    if day.get("day") != today:
        day = dict(day=today, rows={})
    add(day["rows"])
    write(ledger, day)


def billing_day():
    from datetime import datetime, timedelta, timezone

    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def budget_state(root, cfg):
    cap = max(0, float(cfg.get("bili_daily_budget_yuan", 0)))
    data = read(root / "daily-meter.json")
    usage = estimate(data["rows"] if data.get("day") == billing_day() else {}, cfg)
    reason = ""
    if cap:
        from .spending import live_event

        last = live_event(cfg)
        if last.get("mode") == "pause":
            reason = last["reason"]
        if usage["unknown"]:
            reason = "有未计价调用，已暂停新增任务，请核对单价和用量"
        elif (usage["yuan"] or 0) >= cap:
            reason = "今日视频学习估算费用已达预算"
    return dict(limit=cap, yuan=usage["yuan"], unknown=usage["unknown"], reason=reason)


def price(folder, cfg):
    rows = read(folder / "usage.json")
    for k, delta in read(folder / "supplement" / "usage.json").items():
        target = rows.setdefault(k, {})
        for key, value in delta.items():
            target[key] = target.get(key, 0) + value
    return estimate(rows, cfg)


def estimate(rows, cfg):
    from .pricing import resolve, table

    rules, _ = table(cfg)
    total = 0
    unknown = 0
    seconds = 0
    calls = 0
    priced = False
    for key, x in rows.items():
        name = resolve(key.partition("|")[2], cfg, rules)
        rate, label = rules.get(name, ([], ""))
        calls += x["count"]
        seconds += x["seconds"]
        if x["audio"] and len(rate) == 1:
            total += x["audio"] * rate[0] / 3600
        elif len(rate) >= 2 and not x["audio"]:
            disc = 0.5 if label.startswith("国内官方") else 0

            def tokens(k, usage=x, discount=disc):
                return usage.get(k, 0) - discount * usage.get("off_" + k, 0)

            cached = tokens("cached") if len(rate) == 3 else 0
            total += (
                rate[0] * (tokens("input") - cached)
                + rate[1] * tokens("output")
                + rate[-1] * cached
            ) / 1e6
        else:
            unknown += x["count"]
            continue
        unknown += x["unknown"]
        priced |= x["count"] > x["unknown"]
    return dict(
        yuan=round(total, 5) if priced else None,
        unknown=unknown,
        calls=calls,
        seconds=round(seconds, 1),
    )
