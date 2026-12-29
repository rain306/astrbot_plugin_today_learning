"""Read-only integration with optional learning hooks and bounded live QQ feedback."""

import hashlib
import re
from collections import deque

from astrbot.api.message_components import At, Plain, Reply


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def text_of(chain):
    # Keep an unambiguous short text. Never stringify arbitrary event/attachment data.
    if not chain or any(not isinstance(c, (Plain, Reply, At)) for c in chain):
        return ""
    return " ".join(" ".join(c.text for c in chain if isinstance(c, Plain)).split())[
        :131
    ]


class Cooperation:
    def __init__(self, plugin):
        self.plugin = plugin
        self.cfg = plugin.config
        self.sent = {}
        self.pending = {}
        self.previous = {}
        self.links = {}
        self.prompts = {}

    def remember_input(self, event, clean, now):
        """Bridge a standalone same-sender mention during generation, never across turns."""
        g = str(event.get_group_id())
        obj = event.message_obj
        mid = str(obj.message_id or "")
        old = self.prompts.pop(g, None)
        self.previous[g] = mid
        identity = self.identity(event)
        if not identity or not mid:
            return
        _, me, sender = identity
        chain = obj.message or []
        if any(not isinstance(c, (Plain, At)) or
               (isinstance(c, At) and str(c.qq) != me) for c in chain):
            return
        text = text_of(chain)
        if not text and any(isinstance(c, At) for c in chain):
            if old and old[1] == sender and 0 <= now-old[0] <= 30 and len(old[2]) == 1:
                self.prompts[g] = (*old[:2], (*old[2], mid), old[3])
        elif clean(text):
            self.prompts[g] = (now, sender, (mid,), clean(text))


    def partner(self):
        entry = self.plugin.context.get_registered_star("astrbot_plugin_self_learning")
        return getattr(entry, "star_cls", None) if entry and entry.activated else None

    def examples(self):
        from .integrations import standalone

        partner = self.partner()
        cfg = getattr(partner, "plugin_config", None)
        return (
            self.cfg.get("feedback_mode") == "联合盲评入库"
            and partner is not None
            and not standalone(self.plugin.context)
            and getattr(cfg, "enable_style_learning", True)
        )

    @staticmethod
    def marker_present(request):
        values = [getattr(request, "system_prompt", "") or ""]
        values.extend(
            getattr(p, "text", "")
            for p in getattr(request, "extra_user_content_parts", []) or []
        )
        return any("[Few-Shot Dialogue Examples]" in str(s) for s in values)

    def defer(self, request):
        policy = self.cfg.get("feedback_injection", "自研优先")
        if policy == "自研优先":
            return False
        return (
            policy == "只用公开资料和经历"
            or self.marker_present(request)
            or bool(
                getattr(
                    getattr(self.partner(), "plugin_config", None),
                    "enable_llm_hooks",
                    False,
                )
            )
        )

    async def replace_example(self, request, group, replacement):
        """Change only an exact, group-matched examples section in this request."""
        if (
            not replacement
            or self.cfg.get("feedback_injection", "自研优先") != "自研优先"
        ):
            return False
        partner = self.partner()
        if (
            not group
            or not partner
            or not getattr(
                getattr(partner, "plugin_config", None), "enable_llm_hooks", False
            )
        ):
            return False
        lookup = getattr(
            getattr(partner, "db_manager", None), "get_approved_few_shots", None
        )
        if not callable(lookup):
            return False
        import asyncio

        from astrbot.core.agent.message import TextPart

        try:
            examples = await asyncio.wait_for(lookup(group, limit=3), 0.4)
        except Exception:
            return False
        parts = request.extra_user_content_parts
        marks = [
            (n, x)
            for n, x in enumerate(parts)
            if isinstance(x, TextPart) and "[Few-Shot Dialogue Examples]" in x.text
        ]
        if len(marks) != 1:
            return False
        index, part = marks[0]
        if not part.text.startswith("<context>\n") or not part.text.endswith(
            "\n</context>"
        ):
            return False
        body = part.text[len("<context>\n") : -len("\n</context>")]
        for shot in examples or []:
            if not isinstance(shot, str) or not shot.strip():
                continue
            needle = "[Few-Shot Dialogue Examples]\n" + shot
            if body.count(needle) != 1:
                continue
            prefix, _, suffix = body.partition(needle)
            if (prefix and not prefix.endswith("\n\n")) or (
                suffix and not suffix.startswith("\n\n")
            ):
                continue
            keep = "\n\n".join(
                x
                for x in (prefix.removesuffix("\n\n"), suffix.removeprefix("\n\n"))
                if x
            )
            if keep:
                value = TextPart(text="<context>\n" + keep + "\n</context>")
                value.mark_as_temp()
                parts[index] = value
            else:
                parts.pop(index)
            return True
        return False

    def allowed(self, g, sender):
        if g not in self.plugin.zhihu_archive._learning_groups():
            return False
        partner = self.partner()
        if partner is None:
            return not getattr(
                self.plugin.context.get_registered_star("astrbot_plugin_self_learning"),
                "activated",
                False,
            )
        if not getattr(
            getattr(partner, "plugin_config", None), "enable_message_capture", True
        ):
            return False
        filt = getattr(partner, "qq_filter", None)
        if filt is None:
            return True
        return not filt.is_blacklisted("bot", g) and filt.should_collect_message(
            sender, g
        )

    def matches_group(self, event):
        """Match only the configured adapter and AstrBot's two QQ session formats."""
        platform = str(self.cfg.get("zhihu_learning_platform_id") or "").strip()
        group = str(event.get_group_id() or "")
        sender = str(event.get_sender_id() or "")
        if (not platform or not group.isdigit() or not sender.isdigit()
                or event.get_platform_name() != "aiocqhttp"
                or group not in self.plugin.zhihu_archive._learning_groups()):
            return False
        adapter = getattr(event, "get_platform_id", None)
        if callable(adapter) and adapter() != platform:
            return False
        prefix = f"{platform}:GroupMessage:"
        return str(event.unified_msg_origin) in (prefix + group, prefix + sender + "_" + group)

    def identity(self, event):
        g = str(event.get_group_id() or "")
        if not self.matches_group(event):
            return None
        me = str(event.get_self_id() or "")
        sender = str(event.get_sender_id() or "")
        if (
            not me.isdigit()
            or not sender.isdigit()
            or sender == me
            or not self.allowed(g, sender)
        ):
            return None
        return g, me, sender

    def expire(self, now):
        self.prompts = {k:v for k,v in self.prompts.items() if 0 <= now-v[0] <= 90}
        self.sent = {k: v for k, v in self.sent.items() if 0 <= now - v[0] <= 90}
        self.links = {
            k: v for k, v in self.links.items() if v and 0 <= now - v[-1][0] <= 3600
        }
        for k, pool in list(self.pending.items()):
            fresh = {
                token: record
                for token, record in pool.items()
                if 0 <= now - record[1] < 7800
            }
            if fresh:
                self.pending[k] = fresh
            else:
                self.pending.pop(k, None)

    def outgoing(self, event, clean, now):
        identity = self.identity(event)
        if not identity:
            return
        g, me, sender = identity
        result = event.get_result()
        chain = getattr(result, "chain", None)
        answer = clean(text_of(chain))
        if len(answer) < 2:
            return
        if any(isinstance(c, At) and str(c.qq) != sender for c in chain):
            return
        incoming = getattr(event.message_obj, "message", [])
        prev = clean(text_of(incoming))
        mid = str(getattr(event.message_obj, "message_id", "") or "")
        link = self.prompts.get(g)
        bridged = (link and len(link[2]) == 2 and sender == link[1] and mid in link[2]
                   and self.previous.get(g) == link[2][-1] and 0 <= now-link[0] <= 90)
        if bridged and not prev and mid == link[2][-1] and not text_of(incoming):
            prev = link[3]
        if not mid or not prev:
            return
        if any(isinstance(c, Reply) and str(c.id) != mid for c in chain):
            return
        if any(isinstance(c, At) and str(c.qq) != me for c in incoming):
            return
        key = digest(g + "/" + me + "/turn/" + mid + "/" + answer)
        # Late replies may be linked by an explicit quote only.
        if self.previous.get(g) == mid or bridged:
            self.sent[g] = (now, sender, prev, answer, key)
        pool = self.links.setdefault(g, deque(maxlen=128))
        pool.append((now, digest(answer), key))
        return (now, sender, prev, answer, key)

    def incoming(self, event, clean, empty, reject, now, visual=""):
        g = str(event.get_group_id() or "")
        if not self.matches_group(event):
            return
        mid = str(getattr(event.message_obj, "message_id", "") or "")
        if not mid or self.previous.get(g) == mid:
            return
        self.remember_input(event, clean, now)
        last = self.sent.pop(g, None)
        identity = self.identity(event)
        if not identity:
            return
        g, me, sender = identity
        raw = getattr(event.message_obj, "raw_message", None)
        if getattr(raw, "sender", None) and getattr(raw.sender, "is_bot", False):
            return
        chain = event.message_obj.message
        if any(isinstance(c, At) and str(c.qq) != me for c in chain):
            return
        feedback = clean(text_of(chain))
        if visual:
            from astrbot.api.message_components import Image

            caption = text_of([x for x in chain if not isinstance(x, Image)])
            feedback = clean((caption + " [图片反应] " + visual)[:125])
        if not feedback:
            return
        if empty.fullmatch(feedback) and not re.fullmatch(
            r"(?:哈{2,}|笑死|6{3,})[！!。]*", feedback
        ):
            return
        replies = [c for c in chain if isinstance(c, Reply)]
        prev = ""
        if replies:
            parent = replies[0]
            if (
                len(replies) != 1
                or str(parent.sender_id) != me
                or not parent.id
                or not parent.time
            ):
                return
            stamp = int(parent.time)
            if not 0 <= now - stamp <= 3600:
                return
            answer = clean(text_of(parent.chain))
            if len(answer) < 2:
                return
            key = digest(f"{g}/{me}/{parent.id}")
            known = [
                t
                for ts, h, t in self.links.get(g, ())
                if abs(stamp - ts) <= 8 and h == digest(answer)
            ]
            if len(known) == 1:
                key = known[0]
            if last and last[1] == sender and last[4] == key:
                prev = last[2]
        elif last and last[1] == sender and 0 <= now - last[0] <= 90:
            _, _, prev, answer, key = last
        else:
            return
        # Only an adjacent, same-speaker turn, or a verified quote of that turn.
        if prev and not visual and not reject.search(feedback) and hasattr(event,"set_extra"):
            event.set_extra("_today_adjacent", (event.unified_msg_origin, sender, prev, answer, feedback))
        item = {
            "关系": "引用原回复" if replies else "同一群友紧接的三轮对话",
            "上文": prev,
            "机器人的回复": answer,
            "群友反馈": feedback,
        }
        pool = self.pending.setdefault(g, {})
        if key not in pool or reject.search(feedback):
            if len(pool) >= 32 and key not in pool:
                pool.pop(next(iter(pool)))
            pool[key] = (item, now, sender)
            return key

    def drain(self, g, now):
        self.expire(now)
        return {
            key: (item, stamp)
            for key, (item, stamp, user) in self.pending.pop(g, {}).items()
            if self.allowed(g, user)
        }
