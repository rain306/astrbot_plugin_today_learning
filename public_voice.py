"""Public material follows one persona. No private group IDs or feedback in this module."""

import asyncio
import hashlib
import json

from .bili_course import dump, load
from .integrations import _style_source


def owner(cfg):
    return str(cfg.get("public_persona_id") or "").strip()


def scope(cfg):
    name = owner(cfg)
    return "persona:" + hashlib.sha256(name.encode()).hexdigest()[:32] if name else ""


def personality(ctx, cfg):
    name = owner(cfg)
    selected = ctx.persona_manager.get_persona_v3_by_id(name) or cfg.get(
        "_resolved_default"
    )
    if not name or not selected or selected["name"] != name:
        raise ValueError("configured public persona not found")
    return selected


async def selected(ctx, event):
    from inspect import signature

    resolve = ctx.persona_manager.resolve_selected_persona
    fields = signature(resolve).parameters
    args = dict(umo=event.unified_msg_origin, platform_name=event.get_platform_name())
    if "conversation_persona_id" in fields:
        from astrbot.core.persona_error_reply import (
            resolve_event_conversation_persona_id,
        )

        args["conversation_persona_id"] = await resolve_event_conversation_persona_id(
            event, ctx.conversation_manager
        )
    if "provider_settings" in fields:
        args["provider_settings"] = ctx.get_config(event.unified_msg_origin).get(
            "provider_settings", {}
        )
    resolved = await resolve(**args)
    if not isinstance(resolved, tuple) or len(resolved) not in (3, 4):
        return ""
    current = resolved[1]
    return str(current.get("name") or "") if isinstance(current, dict) else ""


def file_for(plugin):
    return (
        plugin.catalog.directory
        / "public-voices"
        / (scope(plugin.config).split(":")[-1] + ".json")
    )


def publish(plugin, url, job):
    if job.get("groups") and scope(plugin.config) not in job["groups"]:
        return
    if job.get("blind_passed") is not True:
        return
    path = file_for(plugin)
    records = load(path)
    sample = job["sample"]
    if not job.get("transfer_check", {}).get("example_ok", True):
        sample = {
            k: sample[k]
            for k in ("technique", "trigger", "twist", "landing", "avoid")
            if k in sample
        }
    records[url] = dict(platform=job.get("platform", "zhihu"), sample=sample)
    if job.get("platform") == "bili" and job.get("transfer_check"):
        from .voice_examples import choices
        records[url]["dialogues"] = choices(job)
    dump(path, records)


async def save_public_note(plugin, job, url):
    ctx = plugin.context
    p = personality(ctx, plugin.config)
    from .shared import engine as resolve

    engine = resolve(plugin)
    if job.get("blind_passed") is not True:
        raise ValueError("unverified material")
    src = job["source"]
    note = (
        "公开作品手法参考，非自身经历。" + job["sample"]["technique"] + "\n来源 " + url
    )
    if job.get("platform") == "bili":
        from .voice_examples import reviewed
        picked = reviewed(job)
        if picked:
            note = "公开作品接话示例，非自身经历。\n群友：" + picked["situation"] + "\n接话：" + picked["expression"] + "\n来源 " + url
    if engine is None:
        from .partners import store

        return store(plugin, scope(plugin.config), url, note, "style")
    key = await engine.add_memory(
        note,
        session_id=scope(plugin.config),
        persona_id=p["name"],
        importance=max(
            0.01, min(1, int(plugin.config.get("memory_importance", 55)) / 100)
        ),
        metadata={
            **_style_source(job.get("platform", "zhihu"), src["topic"], url),
            "category": "external_style_idea",
        },
    )
    if not key:
        raise ValueError("memory not saved")
    return str(key)


class PublicVoice:
    def __init__(self, plugin):
        self.plugin = plugin
        self.path = plugin.catalog.directory / "public.sock"
        self.server = None

    async def start(self):
        if self.path.is_socket():
            self.path.unlink()
        self.server = await asyncio.start_unix_server(
            self.handle, path=str(self.path), limit=8192
        )
        self.path.chmod(0o600)

    async def stop(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            if self.path.is_socket():
                self.path.unlink()

    async def handle(self, reader, writer):
        try:
            req = json.loads(await asyncio.wait_for(reader.readline(), 1))
            data = {}
            await self.plugin._defaults()
            slot = self.plugin.context.get_registered_star("astrbot_plugin_today_tieba")
            enabled = bool(
                slot
                and slot.activated
                and getattr(slot.star_cls, "config", {}).get(
                    "use_shared_learning", True
                )
            )
            if (
                enabled
                and req.get("persona") == owner(self.plugin.config)
                and req.get("persona")
            ):
                personality(self.plugin.context, self.plugin.config)
                if isinstance(req.get("event"), dict):
                    data = {
                        "stored": await self.plugin.record_public_activity(
                            req["persona"], req["event"]
                        )
                    }
                else:
                    data = await self.plugin.public_context(
                        req["persona"], str(req.get("text") or "")[:180]
                    )
            writer.write(json.dumps(data, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
