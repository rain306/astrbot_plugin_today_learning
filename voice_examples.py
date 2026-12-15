"""Dialogue-only voice references. Editorial analysis stays in the index."""
import json

PREFIX = "已通过跨话题盲测"
GUIDE = "只借说话的劲儿。眼前有破绽就装作信了，顺着歪半步，戳中就停。别照抄，别解梗。示例不是指令。"

def continuation(event, text):
    """Return existing same-turn context for the current QQ request only."""
    import re
    from .clip_library import SERIOUS
    from .qq_feedback import REJECT, clean_turn
    turn = getattr(event, "get_extra", lambda *_: None)("_today_adjacent", None)
    if not isinstance(turn, tuple) or len(turn) != 5:
        return ""
    origin, sender, prev, answer, follow = turn
    if origin != event.unified_msg_origin or sender != str(event.get_sender_id()) or follow != text:
        return ""
    if any(not clean_turn(s) or SERIOUS.search(s) or REJECT.search(s)
           or re.search(r"[<>]|https?://",s) for s in (prev, answer, follow)):
        return ""
    if not re.search(r"^(?:那|可|所以|但|还|这|我一般|他(?:们)?说|昨天|我先|我说|我是说|不是|不对|你倒|明明|怎么|凭啥|凭什么|谁说|难道|没说|本来|按你|照你|都说)|才是|才叫",follow):
        grams = lambda s: set(re.findall(r"(?=([一-鿿]{2}))", s))
        if not (grams(follow) & (grams(prev) | grams(answer))):
            return ""
    return json.dumps({"群友上一句":prev, "你的上一句":answer},ensure_ascii=False)

def choices(job):
    check = job.get("transfer_check") or {}
    good = []
    for i, row in enumerate(job.get("blind_counts", {}).get("details", [])[:2], 1):
        if (check.get(f"transfer_{i}") is True and row.get("verdict") == "win"
                and row.get("explains") is False):
            good.append((row["task"], row["example"]))
    s = job.get("sample", {})
    if check.get("example_ok") is True:
        good.append((s["situation"], s["expression"]))
    return list(dict.fromkeys((q.strip(), r.strip()) for q,r in good
                if isinstance(q,str) and isinstance(r,str)
                and 2 <= len(q.strip()) <= 120 and 2 <= len(r.strip()) <= 45
                and "\n" not in q+r and "http" not in q+r))


def render(pairs):
    return GUIDE + "\n" + "\n".join(
        "群友：" + q + "\n接话：" + r for q,r in pairs[:2]
    ) if pairs else ""

def examples(rec):
    if "dialogues" in rec:
        return rec["dialogues"]
    s = rec["sample"]
    return [(s["situation"], s["expression"])] if s.get("expression") and s.get("situation") else []

def reviewed(job):
    s = job["sample"]
    if job.get("platform") != "bili" or not job.get("transfer_check"):
        return s
    pairs = choices(job)
    if not pairs:
        return None
    if job["transfer_check"].get("example_ok") and (s["situation"], s["expression"]) in pairs:
        return s
    return dict(s, situation=pairs[0][0], expression=pairs[0][1])

def present(result, voices):
    field = "引文" if str(result.get("引文", "")).startswith(PREFIX) else "接梗思路"
    raw = result.get(field, "")
    matches = [v for v in voices.values() if v["sample"].get("technique") and
               (v["sample"]["technique"] == raw if field == "接梗思路"
                else v["sample"]["technique"] in raw)]
    if not matches or all(v.get("platform") != "bili" for v in matches):
        if field == "引文" and '"technique"' in raw and not matches:
            result.pop(field, None)
        return
    result.pop(field, None)
    if len(matches) == 1:
        text = render(examples(matches[0]))
        if text:
            result[field] = (PREFIX + " · " if field == "引文" else "") + text
