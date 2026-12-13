"""Bilibili candidate screening. One persona, video and price ledger per batch."""

import asyncio
import time

from .learning_config import Task, choose, generate, instructions
from .video_store import current
from .zhihu_learning import _model_json, screen_material, validate_screen

BATCH_FORMAT = "本轮输入是多组互相独立的材料。每组单独执行上面的初筛标准，只能使用本组引文和组内行号，不比较不同组，不设通过数量。输出改为一个 JSON 数组，每组一项，每项沿用上面要求的对象并增加整数 id，照抄对应输入的 id。拒绝也要返回。禁止遗漏或重复 id。"


def route(cfg):
    original = choose(cfg, "bili_screen_provider")
    if not cfg.get("bili_wide_screen"):
        return original
    provider = str(cfg.get("bili_wide_provider") or "").strip() or original.provider
    override = cfg.get("bili_wide_model") or ""
    if override not in ("", "gpt-6-luna"):
        raise ValueError("unsupported wide model")
    return Task(
        "bili_wide_provider",
        provider,
        cfg.get("bili_wide_provider_effort") or cfg.get("learning_effort", ""),
        "review",
        override,
    )


def width(cfg):
    return (
        max(1, min(10, int(cfg.get("bili_wide_batch_size", 5))))
        if cfg.get("bili_wide_screen")
        else 1
    )


def label(cfg):
    try:
        r = route(cfg)
    except ValueError:
        return "等待模型配置"
    model = r.override or cfg.get("_models", {}).get(r.provider) or r.provider
    return " · ".join(
        [
            ("宽筛" if cfg.get("bili_wide_screen") else "原筛选"),
            model,
            r.effort or "默认档",
            str(width(cfg)) + " 条/批",
        ]
    )


def parse(text, batch):
    try:
        result = _model_json(text, 1200 * len(batch))
    except (TypeError, ValueError):
        return {}
    valid = {}
    for n, job in enumerate(batch, 1):
        if len(batch) > 1:
            if not isinstance(result, list):
                break
            items = [
                r
                for r in result
                if isinstance(r, dict) and type(r.get("id")) is int and r["id"] == n
            ]
            if len(items) != 1:
                continue
            row = items[0]
        else:
            row = result
        try:
            valid[n] = validate_screen(job["source"], row)
        except (TypeError, KeyError, ValueError):
            continue
    return valid


async def prepare(arc, job, state):
    p = arc.plugin
    cfg = p.config
    if (
        not cfg.get("bili_wide_screen")
        or job.get("screening")
        or job.get("wide_pending")
    ):
        return
    if not hasattr(arc, "_wide_lock"):
        arc._wide_lock = asyncio.Lock()
    async with arc._wide_lock:
        if job.get("screening") or job.get("wide_pending"):
            return
        task = route(cfg)
        prompt = (
            instructions(p.context, cfg, "style_bili_screen")
            + "\n"
            + cfg["style_bili_wide"].strip()[:3000]
        )
        batch = [job]
        day = job["learning_day"]
        cap = int(cfg.get("bili_learning_daily_limit", 0))
        used = (
            sum(
                j.get("platform") == "bili" and j.get("learning_day") == day
                for j in state.values()
            )
            if cap
            else 0
        )
        ctx = current.get()
        supplement = bool(ctx and ctx[0].name == "supplement")
        now = time.time()
        for key, other in state.items():
            if len(batch) >= width(cfg) or job.get("wide_solo"):
                break
            if (
                other is job
                or other.get("platform") != "bili"
                or other.get("video_key") != job["video_key"]
                or other.get("video_owner") != job["video_owner"]
                or not other.get("source")
                or set(other.get("groups", {})) != set(job["groups"])
                or any(other["groups"].values())
                or other.get("attempts", 0)
                or other.get("status")
                or other.get("held")
                or other.get("retry_at", 0) > now
                or other.get("screening")
                or other.get("wide_pending")
                or other.get("wide_solo")
                or other.get("model_roles")
            ):
                continue
            if (
                cfg.get("dedup_pre")
                and other.get("dedup", {}).get("pre", {}).get("duplicate") is not False
            ):
                continue
            if cap and other.get("learning_day") != day and used >= cap:
                continue
            if not supplement and not p.course.valid(key, other):
                continue
            if other.get("learning_day") != day:
                used += 1
            batch.append(other)
        materials = [screen_material(j["source"]) for j in batch]
        body = materials[0]
        if len(batch) > 1:
            body = [dict(id=i, **m) for i, m in enumerate(materials, 1)]
            prompt += "\n" + BATCH_FORMAT
        text = await generate(p.context, task, prompt, body)
        valid = parse(text, batch)
        meta = dict(
            model=task.override
            or cfg.get("_models", {}).get(task.provider)
            or task.provider,
            provider=task.provider,
            effort=task.effort,
            size=len(batch),
        )
        for n, entry in enumerate(batch, 1):
            entry["learning_day"] = day
            if n in valid:
                entry["wide_pending"] = valid[n]
                entry["wide_meta"] = dict(
                    meta, solo_retry=bool(entry.pop("wide_solo", False))
                )
            else:
                entry["wide_solo"] = True
        arc._write(arc.learning_path, state)
        if not job.get("wide_pending"):
            if len(batch) > 1:
                # Retry just the missing item. The other valid results are already durable.
                text = await generate(
                    p.context,
                    task,
                    prompt.rsplit("\n" + BATCH_FORMAT, 1)[0],
                    materials[0],
                )
                parsed = parse(text, [job])
                if parsed:
                    job["wide_pending"] = parsed[1]
                    job["wide_meta"] = dict(meta, size=1, solo_retry=True)
                    job.pop("wide_solo", None)
                    arc._write(arc.learning_path, state)
            if not job.get("wide_pending"):
                raise ValueError("invalid model JSON")
