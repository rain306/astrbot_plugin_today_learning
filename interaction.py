"""QQ group interactions. Use structured types only, never interpret chat as events."""

import re
from datetime import datetime
from typing import NamedTuple

from astrbot.api.message_components import At, Face, Plain, Poke, Reply

START = "=== 历史消息上下文 ==="
END = "=== 以上全部是历史消息，你已经处理过了，不要重复回答 ==="
STAMP = re.compile(
    r"(?m)^(?:【📦近期未回复】 )?\[(\d{4}-\d\d-\d\d) \S+ (\d\d:\d\d:\d\d)\] [^\n]{1,100}?\(ID:(\d+)\):[ \t]"
)
KINDS = {
    "image": "图片",
    "record": "语音",
    "video": "视频",
    "file": "文件",
    "forward": "转发",
    "node": "转发",
    "nodes": "转发",
    "json": "卡片",
    "xml": "卡片",
    "share": "分享",
    "music": "音乐",
    "contact": "名片",
    "location": "位置",
    "mface": "表情包",
    "face": "表情",
    "dice": "骰子",
    "shake": "抖动",
    "rps": "猜拳",
    "button": "按钮",
    "buttoninteraction": "按钮",
    "actionrow": "操作栏",
}


class Signal(NamedTuple):
    kind: str
    label: str
    caption: str = ""
    quoted: bool = False


def _field(value, key):
    return value.get(key) if isinstance(value, dict) else getattr(value, key, None)


def signal(event, cfg):
    chain = getattr(event.message_obj, "message", None) or ()
    names, captions, parts = [], [], []
    quoted = mentioned = quoted_media = False
    for c in chain:
        if isinstance(c, Plain):
            if c.text and c.text.strip():
                captions.append(c.text.strip())
        elif isinstance(c, At):
            mentioned = True
            if str(c.qq) != str(event.get_self_id()):
                return None
        elif isinstance(c, Reply):
            quoted = True
            quoted_media = any(
                not isinstance(part, (Plain, At))
                for part in getattr(c, "chain", ()) or ()
            )
        else:
            parts.append(c)
            t = _field(c, "type") or type(c).__name__
            names.append(str(getattr(t, "name", t)).rsplit(".", 1)[-1].lower())

    raw = _field(_field(event.message_obj, "raw_message"), "message")
    if isinstance(raw, (list, tuple)):
        for c in raw:
            t = str(_field(c, "type") or "").lower()
            # Keep successful transcriptions and expanded forward text on the text route.
            if t in {"mface", "xml", "json", "file"} and t not in names:
                names.append(t)
    text = " ".join(captions)
    if text.startswith(("/", "!", "#")):
        return None
    if not names:
        if quoted_media and cfg.get("qq_media_enabled", True):
            return Signal("media", "引用消息含有附件或互动。", text, True)
        if (
            mentioned
            and not text
            and not quoted
            and cfg.get("qq_gesture_enabled", True)
        ):
            return Signal("mention", "对方单独提到了你。", "", False)
        return None
    if any(isinstance(c, Poke) for c in parts):
        if len(names) != 1 or text or quoted or not cfg.get("qq_gesture_enabled", True):
            return None
        me = str(event.get_self_id())
        target = getattr(parts[0], "target_id", None)
        value = target() if callable(target) else getattr(parts[0], "id", None)
        return (
            Signal("poke", "对方戳了你。")
            if me.isdigit() and str(value) == me
            else None
        )
    if (
        not text
        and not quoted
        and len(parts) == len(names)
        and all(isinstance(c, Face) for c in parts)
    ):
        return (
            Signal("face", "对方发了表情。")
            if cfg.get("qq_gesture_enabled", True)
            else None
        )
    if cfg.get("qq_media_enabled", True):
        tags = dict.fromkeys(KINDS.get(t, "其他消息组件") for t in names)
        return Signal("media", "本条包含" + "、".join(tags) + "。", text, quoted)
    return None


def window(prompt, timestamp, sender, seconds, limit, *, group=False):
    """Shorten only a recognized history block. Never split a turn or cut the current batch."""
    if (
        not isinstance(prompt, str)
        or prompt.count(START) != 1
        or prompt.count(END) != 1
        or limit <= 0
        or seconds <= 0
    ):
        return prompt, None
    before, _, body = prompt.partition(START)
    history, marker, current = body.partition(END)
    rows = list(STAMP.finditer(history))
    if not marker or not current.strip() or not rows:
        return prompt, None
    try:
        now = datetime.fromtimestamp(float(timestamp))
        recent = ""
        stop = len(history)
        for m in reversed(rows[-4:]):
            at = datetime.fromisoformat(m[1] + " " + m[2])
            age = (now - at).total_seconds()
            if age < 0:
                return prompt, None
            if age > seconds or len(history) - m.start() > limit:
                break
            if not group and m[3] != str(sender):
                break
            recent = history[m.start() : stop] + recent
            stop = m.start()
    except (TypeError, OSError, OverflowError, ValueError):
        return prompt, None
    return before + START + "\n" + recent + "\n" + END + current, bool(recent)


def project(event, cfg, prompt, action):
    if action.quoted or action.caption:
        return prompt, None
    return window(
        prompt,
        getattr(event.message_obj, "timestamp", None),
        event.get_sender_id(),
        min(900, int(cfg.get("qq_gesture_seconds", 180))),
        min(1400, int(cfg.get("qq_recent_chars", 1400))),
        group=action.kind == "media",
    )
