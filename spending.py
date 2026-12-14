"""Daily reference FX, cost projection and per-request budget controls."""

import asyncio
import json
import math
import time
import urllib.request
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from .pricing import BEIJING, resolve, table, valley
from .public_voice import scope
from .routes import levels
from .video_store import billing_day, current, owner_dir, read, write

FX_URLS = [
    ("ExchangeRate-API", "https://open.er-api.com/v6/latest/USD"),
    ("Frankfurter", "https://api.frankfurter.dev/v1/latest?base=USD&symbols=CNY"),
]


class BudgetWait(Exception):
    pass


def quote(cfg):
    manual = dict(
        rate=float(cfg.get("bili_usd_cny") or 7),
        source="手动汇率",
        date="",
        manual=True,
    )
    if not cfg.get("bili_auto_fx", True):
        return manual
    try:
        v = read(Path(cfg["_prices_path"]).with_name("usd-cny.json"))
        if 0 < float(v["rate"]) <= 100 and 0 <= time.time() - v["stamp"] < 7 * 86400:
            return dict(v, stale=v["date"] != billing_day(), manual=False)
    except (ValueError, TypeError, OSError, KeyError):
        pass
    return dict(manual, stale=True, source="备用汇率")


def update_fx(cfg, force=False):
    if not cfg.get("bili_auto_fx", True):
        return quote(cfg)
    path = Path(cfg["_prices_path"]).with_name("usd-cny.json")
    now = time.time()
    prev = quote(cfg)
    if not force and (
        prev.get("date") == billing_day() or now - prev.get("stamp", 0) < 1800
    ):
        return prev
    for name, url in FX_URLS:
        try:
            with urllib.request.urlopen(url, timeout=6) as response:
                if response.geturl() != url:
                    continue
                data = json.loads(response.read(120000))
            if data.get("base_code", data.get("base")) != "USD":
                continue
            rate = float(data["rates"]["CNY"])
            date = (
                datetime.fromtimestamp(data["time_last_update_unix"], BEIJING).date()
                if "time_last_update_unix" in data
                else datetime.fromisoformat(data["date"]).date()
            )
            if (
                not 0 < rate <= 100
                or not 0 <= (datetime.now(BEIJING).date() - date).days <= 6
            ):
                continue
            if prev.get("date", "") > date.isoformat():
                continue
            write(
                path,
                dict(rate=rate, source=name, date=date.isoformat(), stamp=int(now)),
            )
            return quote(cfg)
        except Exception:
            continue
    return dict(prev, refresh_failed=True)


async def maintain(p):
    while True:
        try:
            await asyncio.to_thread(update_fx, p.config)
        except (ValueError, OSError, KeyError, TypeError):
            pass
        await asyncio.sleep(1800)


def folder(cfg):
    return owner_dir(Path(cfg["_prices_path"]).parent, scope(cfg))


def state_file(cfg):
    return folder(cfg) / "budget-checkpoint.json"


def event(cfg, mode, reason, cost=0):
    f = state_file(cfg)
    f.parent.mkdir(parents=True, exist_ok=True)
    write(
        f,
        dict(
            mode=mode,
            reason=reason,
            forecast=round(cost, 5),
            day=billing_day(),
            at=int(time.time()),
            cap=cfg["bili_daily_budget_yuan"],
        ),
    )


def live_event(cfg):
    if (
        not cfg.get("bili_daily_budget_yuan")
        or not cfg.get("_prices_path")
        or not scope(cfg)
    ):
        return {}
    row = read(state_file(cfg))
    if row.get("mode") == "pause" and time.time() - row.get("at", 0) > 900:
        return {}
    if (
        row.get("day") == billing_day()
        and row.get("cap") == cfg["bili_daily_budget_yuan"]
    ):
        return row
    return {}


def projection(cfg, model, size, out, seconds=0):
    rules, _ = table(cfg)
    name = resolve(model, cfg, rules)
    rates, src = rules.get(name, ([], ""))
    if seconds and len(rates) == 1:
        return rates[0] * seconds / 3600
    if seconds or len(rates) < 2:
        return None
    disc = 0.5 if src.startswith("国内官方") and valley(cfg) else 1.0
    return (size * rates[0] + out * rates[1]) * disc / 1e6


def plan(cfg, job, model, chars=0, seconds=0, route=None):
    from .video_store import budget_state

    cap = cfg.get("bili_daily_budget_yuan") or 0
    if not cap:
        return route, 0
    budget = budget_state(folder(cfg), cfg)
    if budget["reason"]:
        raise BudgetWait(budget["reason"])
    spent = (budget["yuan"] or 0) + cfg.get("_reserved", 0)
    remaining = cap - spent
    tokens = max(128, math.ceil(chars * 0.85))
    output = (
        1000
        if job
        in (
            "visual",
            "bili_planner_provider",
            "bili_danmaku_provider",
            "bili_comment_provider",
        )
        else 480
    )
    initial = projection(cfg, model, tokens, output, seconds)
    safety = 1 + cfg.get("bili_budget_margin", 20) / 100
    if initial is None:
        event(cfg, "pause", "调用前无法取得模型单价，请补充费用规则")
        raise BudgetWait("unpriced")
    mode = ""
    cost = initial
    pressure = (
        spent >= cap * cfg.get("bili_economy_at", 75) / 100
        or initial * safety > remaining
    )
    if (
        pressure
        and cfg.get("bili_adaptive_budget", True)
        and route
        and route.role != "writer"
    ):
        from .learning_config import choose
        from .wide_screen import route as screen

        # Only the lower-risk stages may change provider. Judges, exam and transfer checks keep their models.
        eligible = job in (
            "bili_planner_provider",
            "bili_comment_provider",
            "bili_danmaku_provider",
            "bili_screen_provider",
            "bili_wide_provider",
            "dedup_provider",
        )
        if eligible:
            base = cfg.get("_models", {}).get(model, model).split("/")[-1]
            if "low" in levels(base) and route.effort not in ("none", "minimal", "low"):
                route = replace(route, effort="low")
                mode = "候选提取与筛选使用低强度推理"
            if cfg.get("bili_economy_provider") or cfg.get("bili_wide_screen"):
                other = (
                    choose(cfg, "bili_economy_provider")
                    if cfg.get("bili_economy_provider")
                    else screen(cfg)
                )
                alt = projection(cfg, other.override or other.provider, tokens, output)
                if alt is not None and alt < initial:
                    route = replace(other, key=job, effort="low")
                    mode = "候选提取与筛选使用经济模型 " + (
                        other.override or other.provider
                    )
                    cost = alt
    reserve = cost * safety
    if reserve > remaining:
        if reserve > remaining + cfg.get("_reserved", 0):
            event(
                cfg,
                "pause",
                "剩余额度不足以覆盖下一次调用及预留量，保留进度，次日继续",
                reserve,
            )
        raise BudgetWait("insufficient")
    if mode:
        event(cfg, "economy", mode, reserve)
    return route, reserve


class Guard:
    def __init__(self, job, model, chars=0, seconds=0, route=None):
        self.cfg = current.get()[1] if current.get() else {}
        self.route, self.cost = plan(self.cfg, job, model, chars, seconds, route)

    def __enter__(self):
        self.cfg["_reserved"] = self.cfg.get("_reserved", 0) + self.cost
        return self.route

    def __exit__(self, *args):
        value = self.cfg.get("_reserved", 0) - self.cost
        if value < 1e-8:
            self.cfg.pop("_reserved", None)
        else:
            self.cfg["_reserved"] = value


def status(p):
    from .video_store import budget_state, roots

    cfg = p.config
    alerts = []
    fx = quote(cfg)
    sid = scope(cfg)
    budget = {}
    e = {}

    def add(title, body, level="attention"):
        alerts.append(dict(title=title, body=body, level=level))

    if sid and getattr(p,"exchange",None):
        rows=read(p.exchange.path()).values()
        pending=sum(x.get("sync") in ("pending","sending") for x in rows)
        stuck=sum(x.get("sync")=="attention" for x in rows)
        if pending or stuck:
            add("公开经历同步", f"等待核对 {pending} 条，需检查 {stuck} 条。已保留本地经历。", "attention" if stuck else "info")
    if fx.get("stale"):
        add(
            "汇率待更新",
            "正在沿用 " + fx["source"] + " " + fx["date"] + "，请检查网络或手动刷新。",
        )
    if sid:
        budget = budget_state(folder(cfg), cfg)
        e = live_event(cfg)
        if budget["reason"]:
            add("视频学习已暂停", budget["reason"])
        elif e.get("mode") == "economy":
            add("已启用节省策略", e["reason"], "info")
        if budget["unknown"]:
            add("费用不完整", f"今日 {budget['unknown']} 次调用缺少价格或用量。")
        for r in roots(p.catalog.directory, sid):
            d = read(r / "supplement.json")
            if d.get("owner") != sid:
                continue
            if d.get("status") == "paused":
                add("归档补学暂停", str(d.get("issue") or d.get("phase", "")))
            elif d.get("status") == "running" and d.get("last_issue"):
                problem = d["last_issue"]
                if (
                    d.get("waiting")
                    or d.get("phase") == "extract"
                    and time.time() - d.get("updated", 0)
                    < cfg.get("bili_retry_gap", 300)
                ):
                    add(
                        "补学等待重试",
                        str(problem.get("reason", ""))
                        + " · "
                        + str(d.get("video", "")),
                    )
        queue = (
            getattr(p.course, "state", {}).get("queue", {})
            if getattr(p.course, "bound", None) == sid
            else {}
        )
        for item in queue.values():
            if isinstance(item, dict) and item.get("status") in ("held", "deferred"):
                add(
                    "视频待处理" if item["status"] == "held" else "视频稍后重试",
                    str(item.get("bv", "")) + " " + str(item.get("error", "")),
                )
    return dict(fx=fx, budget=budget, event=e, items=alerts)
