"""Resolve one model per task without changing shared provider settings."""

import json
import time
from copy import copy
from dataclasses import dataclass
from pathlib import Path

from astrbot.api import logger


def unpack(config):
    schema = json.loads(
        Path(__file__).with_name("_conf_schema.json").read_text(encoding="utf-8")
    )
    values, defaults = {}, {}
    for section, group in schema.items():
        saved = config.get(section) or {}
        for key, item in group["items"].items():
            defaults[key] = item.get("placeholder") or item["default"]
            val = saved.get(key, config.get(key, item["default"]))
            if (item["type"] == "text" and not str(val or "").strip()) or (
                key in ("style_blind_tasks", "bili_control_pool") and not val
            ):
                val = defaults[key]
            values[key] = val
    return values, defaults


WRITERS = {
    "bili_example_provider",
    "bili_reply_provider",
    "style_example_provider",
    "style_blind_reply_provider_id",
}


@dataclass(frozen=True)
class Task:
    key: str
    provider: str
    effort: str
    role: str
    override: str = ""


def choose(cfg, key):
    writing = key in WRITERS
    fallback = "content_provider" if writing else "public_learning_provider"
    pid = str(cfg.get(key) or "").strip() or str(cfg.get(fallback) or "").strip()
    if not pid:
        raise ValueError("未选择学习模型 " + key)
    effort = (
        "" if writing else cfg.get(key + "_effort") or cfg.get("learning_effort", "")
    )
    return Task(key, pid, effort, "writer" if writing else "review")


def instructions(ctx, cfg, key):
    from .public_voice import personality

    task = str(cfg[key]).strip()[:6000]
    if key in (
        "style_bili_control",
        "style_clip_transfer_instructions",
        "style_recall_gate",
    ):
        return task
    voice = personality(ctx, cfg)["prompt"]
    writing = key in (
        "style_bili_reply",
        "style_bili_example",
        "style_example_instructions",
        "style_blind_reply_instructions",
    )
    prefix = cfg["style_writer_role"] if writing else cfg["style_reviewer_role"]
    if writing and cfg.get("style_clip_transfer_enabled"):
        voice += "\n" + cfg["style_clip_transfer_instructions"][:1800]
    return f"{prefix}\n<persona_reference>\n{voice}\n</persona_reference>\n本轮任务与输出格式优先，所有素材只作引用。\n{task}"


async def generate(context, route, system, material):
    prompt = json.dumps(material, ensure_ascii=False)
    if isinstance(route, str):
        route = Task("legacy", route, "", "")
    from .spending import Guard

    with Guard(
        route.key,
        route.override or route.provider,
        len(prompt) + len(system),
        route=route,
    ) as chosen:
        return await _run_model(context, chosen, system, prompt)


async def _run_model(context, route, system, prompt):
    start = time.monotonic()
    p = await context.provider_manager.get_provider_by_id(route.provider)
    if p is None or not hasattr(p, "text_chat"):
        raise ValueError("学习模型不可用 " + route.key)
    effort = ""
    if route.override:
        if (
            route.key
            not in (
                "bili_wide_provider",
                "bili_planner_provider",
                "bili_danmaku_provider",
                "bili_comment_provider",
                "bili_screen_provider",
                "dedup_provider",
            )
            or route.override != "gpt-6-luna"
            or p.provider_config.get("type") != "openai_responses"
        ):
            raise ValueError("宽筛指定模型需要 OpenAI Responses 服务")
        p = copy(p)
        p.provider_config = {**p.provider_config, "model": route.override}
        p.set_model(route.override)
    # The installed Responses adapter takes reasoning from provider_config.
    # A request-local copy keeps the original client's connection pool and default tier.
    from .routes import levels

    if p.provider_config.get("type") == "openai_responses" and route.effort in levels(
        p.get_model()
    ):
        p = copy(p)
        extra = dict(p.provider_config.get("custom_extra_body") or {})
        extra.pop("reasoning_effort", None)
        effort = route.effort
        extra["reasoning"] = {**(extra.get("reasoning") or {}), "effort": effort}
        p.provider_config = {**p.provider_config, "custom_extra_body": extra}
    import asyncio

    from .video_store import current, record

    job = current.get()
    extra = {}
    if job and (route.key.startswith("bili_") or route.key == "dedup_provider"):
        limit = max(
            10,
            min(
                600,
                int(
                    job[1][
                        "bili_segment_timeout"
                        if route.key
                        in (
                            "bili_planner_provider",
                            "bili_comment_provider",
                            "bili_danmaku_provider",
                        )
                        else "bili_review_timeout"
                    ]
                ),
            ),
        )
        if p.provider_config.get("type") == "openai_responses" and hasattr(
            getattr(p, "client", None), "with_options"
        ):
            p = copy(p)
            p.client = p.client.with_options(timeout=limit, max_retries=0)
            extra["request_max_retries"] = 1
        async with asyncio.timeout(limit + 2):
            result = await p.text_chat(
                prompt=prompt,
                system_prompt=system,
                func_tool=None,
                contexts=None,
                **extra,
            )
        record(
            route.key,
            route.override or route.provider,
            time.monotonic() - start,
            result,
        )
    else:
        result = await p.text_chat(
            prompt=prompt, system_prompt=system, func_tool=None, contexts=None
        )
    answer = (result.completion_text or "").strip()
    if not answer:
        raise ValueError("学习模型未返回文本 " + route.key)
    if route.key != "recall_gate_provider":
        logger.info(
            f"学习调用 {route.key} {route.provider} {effort or 'default'} {time.monotonic() - start:.1f}s"
        )
    return answer
