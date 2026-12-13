"""API list prices, per million tokens or per hour. No account data sent."""

import json
import math
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

URL = "https://openrouter.ai/api/v1/models"
CNY = {
    "deepseek-flash": [2, 8, 0.04],
    "deepseek-v4-pro": [9, 27, 0.30],
    "qwen-flash": [0.15, 1.5, 0.03],
    "qwen-plus": [0.8, 2],
    "mimo-v2.5-asr": [0.5],
    "mimo-v2.6-flash": [1, 2, 0.02],
    "mimo-v2.6-pro": [3, 6, 0.025],
    "qwen3-asr-flash-realtime": [1.188],
    "fun-asr": [0.792],
}
USD = {
    "gpt-6.3-astra": [8, 40],
    "gpt-6.2-sol": [2, 10, 0.1],
    "gpt-6.1-terra": [1, 5, 0.05],
    "gpt-6-luna": [0.1, 0.5, 0.01],
    "gpt-5.4-mini": [0.75, 4.5],
    "gpt-5.4-nano": [0.2, 1.25],
    "gpt-5": [1.25, 10],
    "gpt-4o-transcribe": [0.36],
    "gpt-4o-mini-transcribe": [0.18],
}
REFERENCE = {
    "xiaomi/mimo-v2.6-flash": [0.14, 0.28],
    "xiaomi/mimo-v2.6-pro": [0.435, 0.87],
    "moonshotai/kimi-k2.5": [0.50, 2.5],
    "anthropic/claude-sonnet-4.6": [3, 15],
    "z-ai/glm-5": [1, 3.2],
}
BEIJING = timezone(timedelta(hours=8))


def valid(values):
    return (
        len(values) in (1, 2, 3)
        and all(math.isfinite(n) and 0 <= n < 1e6 for n in values)
        and any(values)
    )


def parse(doc):
    rows = {}
    for obj in doc.get("data", []):
        name = obj.get("id", "")
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,60}/[a-zA-Z0-9_.-]{1,100}", name):
            continue
        try:
            price = obj["pricing"]
            if float(price.get("request") or 0) != 0:
                continue
            rates = [round(float(price[k]) * 1e6, 7) for k in ("prompt", "completion")]
            if price.get("input_cache_read") is not None:
                rates.append(round(float(price["input_cache_read"]) * 1e6, 7))
            if valid(rates) and min(rates[:2]) > 0:
                rows[name] = rates
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    if len(rows) < 30 or not any(x.startswith("openai/") for x in rows):
        raise ValueError("incomplete price list")
    return rows


def update(cfg):
    from .video_store import write

    with urllib.request.urlopen(URL, timeout=12) as response:
        if response.geturl() != URL:
            raise ValueError
        data = response.read(5_000_001)
    if len(data) > 5_000_000:
        raise ValueError
    rows = parse(json.loads(data))
    path = Path(cfg["_prices_path"])
    if path.is_symlink():
        raise ValueError
    cache = {"stamp": datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M"), "rates": rows}
    write(path, cache)
    return {"count": len(rows), "stamp": cache["stamp"]}


def manual(lines):
    rows = {}
    for line in lines:
        name, *raw = line.strip().split("|")
        values = list(map(float, raw))
        if not name.strip() or len(values) > 3 or not valid(values):
            raise ValueError
        rows[name.strip()] = values
    return rows


def table(cfg, layer="active"):
    from .spending import quote

    fx = float(quote(cfg)["rate"])
    if not 0 < fx <= 100:
        fx = 7
    rows = {}
    stamp = ""
    online = {}

    def add(k, v, label, scale=1):
        rows[k] = ([round(n * scale, 8) for n in v], label)

    for k, v in REFERENCE.items():
        add(k, v, "OpenRouter · 内置", fx)
    for k, v in USD.items():
        add(k, v, "OpenAI · 内置", fx)
    try:
        path = Path(cfg["_prices_path"])
        if path.is_file() and not path.is_symlink():
            doc = json.loads(path.read_text("utf8"))
            for k, v in doc["rates"].items():
                if valid(v):
                    online[k] = ([round(n * fx, 8) for n in v], "OpenRouter")
                    if (
                        k.startswith("openai/")
                        and k.split("/")[1] in USD
                        and len(USD[k.split("/")[1]]) > 1
                    ):
                        online[k.split("/")[1]] = online[k]
            stamp = doc["stamp"]
    except (KeyError, ValueError, TypeError, OSError, AttributeError):
        pass
    for k, v in CNY.items():
        label = (
            "国内官方 · 峰价"
            if k.startswith("deepseek-")
            else "小米 · 国内"
            if k.startswith("mimo-")
            else "百炼 · 北京基础价"
        )
        add(k, v, label)
        if k.startswith("mimo-"):
            add("xiaomi/" + k, v, label)
    if layer == "builtin":
        return rows, stamp
    if layer == "online":
        return online, stamp
    if cfg.get("bili_price_mode") == "在线优先":
        rows.update(online)
    else:
        rows = {**online, **rows}
    if layer == "manual":
        rows = {}
    for line in cfg.get("bili_fee_table") or []:
        try:
            for k, v in manual([line]).items():
                add(k, v, "手动")
        except (AttributeError, TypeError, ValueError):
            continue
    return rows, stamp


def resolve(pid, cfg, rows):
    model = cfg.get("_models", {}).get(pid) or pid
    names = list(dict.fromkeys((pid, model, model.split("/")[-1], pid.split("/")[-1])))
    for name in names:
        if name in rows and rows[name][1] == "手动":
            return name
    prefer_online = cfg.get("bili_price_mode") == "在线优先"
    for name in names:
        if name in rows and (rows[name][1] == "OpenRouter") == prefer_online:
            return name
    for name in names:
        if name in rows:
            return name
    candidates = [k for k in rows if "/" in k and k.split("/")[-1] in names]
    if len(candidates) == 1:
        return candidates[0]
    return ""


def valley(cfg, now=None):
    t = now or datetime.now(BEIJING)
    return (
        t.weekday() >= 5
        or t.date().isoformat() in cfg.get("bili_price_holidays", [])
        or not (9 <= t.hour < 12 or 14 <= t.hour < 18)
    )
