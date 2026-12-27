"""QQ group interactions. Use structured types only, never interpret chat as events."""

import re
from datetime import datetime
from typing import NamedTuple

from astrbot.api.message_components import At, Face, Plain, Poke, Reply

START = "=== 历史消息上下文 ==="
END = "=== 以上全部是历史消息，你已经处理过了，不要重复回答 ==="
# Match the FIRST sender header only. A conversation copy can contain a
# second timestamp and ID in its body, while its outer time is the merge time.
STAMP = re.compile(
    r"(?m)^(?:【📦近期未回复】 )?\[(\d{4}-\d\d-\d\d) \S+ (\d\d:\d\d:\d\d)\] "
    r"(?:(?!\(ID:)[^\r\n]){1,100}\(ID:([^()\s:]{1,100})\):[ \t]"
)
# Untimed assistant copies in the appended conversation have no reliable
# relationship to the preceding platform turn. Do not append them to it.
COPY_AI = re.compile(r"(?m)^【禁止重复-你的历史回复】AI\(ID:[^()\r\n]+\):[ \t]")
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


class Projection(NamedTuple):
    text: str
    recent: bool | None
    reason: str
    kept: int = 0
    skipped: int = 0


def _select(prompt, timestamp, sender, seconds, limit, group):
    if limit <= 0 or seconds <= 0:
        return Projection(prompt, None, "disabled")
    if (not isinstance(prompt, str) or prompt.count(START) != 1 or prompt.count(END) != 1):
        return Projection(prompt, None, "unrecognized_boundary")
    before, _, body = prompt.partition(START)
    history, marker, current = body.partition(END)
    if not marker or not current.strip():
        return Projection(prompt, None, "missing_current")
    try:
        now = datetime.fromtimestamp(float(timestamp))
    except (TypeError, OSError, OverflowError, ValueError):
        return Projection(prompt, None, "missing_timestamp")

    # GCP appends old conversation copies after the platform history. Treat
    # their outer header as a boundary, never as a real sender or timestamp.
    # Cached turns can still follow them when the queue is merged.
    turns = []
    skipped = 0
    copied = False
    rows = list(STAMP.finditer(history))
    if not rows:
        return Projection(prompt, None, "unknown_history")
    for i, row in enumerate(rows):
        if row[3].startswith("history_user_"):
            copied = True
        if row[0].startswith("【📦近期未回复】 "):
            copied = False
        if copied or not row[3].isdigit():
            skipped += 1
            continue
        end = rows[i + 1].start() if i + 1 < len(rows) else len(history)
        assistant = COPY_AI.search(history, row.end(), end)
        turns.append((row, assistant.start() if assistant else end))

    parts = []
    remaining = limit
    reason = "no_platform_turn"
    for row, end in reversed(turns):
        try:
            age = (now - datetime.fromisoformat(row[1] + " " + row[2])).total_seconds()
        except ValueError:
            skipped += 1
            continue
        if age < 0:
            # A concurrent insert cannot make earlier, valid turns disappear.
            skipped += 1
            reason = "after_event"
            continue
        if age > seconds:
            reason = "expired"
            break
        if not group and row[3] != str(sender):
            reason = "other_sender"
            break
        size = end - row.start()
        if size > remaining:
            reason = "char_limit"
            break
        parts.append(history[row.start():end])
        remaining -= size
        if len(parts) == 4:
            break
    selected = "".join(reversed(parts))
    text = before + START + "\n" + selected + "\n" + END + current
    return Projection(text, bool(parts), "kept" if parts else reason, len(parts), skipped)


def window(prompt, timestamp, sender, seconds, limit, *, group=False):
    """Keep the original pair interface for other callers."""
    return _select(prompt, timestamp, sender, seconds, limit, group)[:2]


def project_details(event, cfg, prompt, action):
    if action.quoted or action.caption:
        return Projection(prompt, None, "quoted" if action.quoted else "caption")
    return _select(
        prompt,
        getattr(event.message_obj, "timestamp", None),
        event.get_sender_id(),
        min(900, int(cfg.get("qq_gesture_seconds", 180))),
        min(1400, int(cfg.get("qq_recent_chars", 1400))),
        action.kind == "media",
    )


def project(event, cfg, prompt, action):
    return project_details(event, cfg, prompt, action)[:2]
