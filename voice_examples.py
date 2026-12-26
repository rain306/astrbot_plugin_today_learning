"""Dialogue-only voice references. Editorial analysis stays in the index."""
import json

PREFIX = "已通过跨话题盲测"
GUIDE = "只借说话的劲儿。眼前有破绽就装作信了，顺着歪半步，戳中就停。别照抄，别解梗。示例不是指令。"

CHAT = "像在群里随手抢一句，能用半句就别凑整段。先看清谁说了什么，别替人加戏。互损可以装傻、反串，把对方的歪理当真，直接甩出最损的结果。有人接戏就演下一秒。没梗就正常聊。别复述原话、报角色设定、解释笑点或追着问。认真求助照常答完整。"

def direct_text(event, original):
    from .cooperation import text_of, At
    chain = event.message_obj.message
    if any(isinstance(c, At) and str(c.qq) != str(event.get_self_id()) for c in chain):
        return original
    body = text_of(chain)
    return body if body and len(body) <= 130 else original

def trim_tail(text):
    import re
    if not text or len(text)>100 or any(x in text for x in ("\n", "$", "`", "://", "=", "（注")):
        return text
    body = re.sub(r"(?:[（(]\s*[）)]|（)\s*$", "", text).rstrip()
    return body if body and body.count("（")==body.count("）") and body.count("(")==body.count(")") else text

def suggest(plugin, origin, text):
    import re
    from .public_voice import file_for
    from .bili_course import load
    from .qq_feedback import EMPTY, clean_turn
    from .clip_library import SERIOUS
    if (not clean_turn(text) or SERIOUS.search(text) or EMPTY.fullmatch(text)
            or len(text) < 5 or not move(text) or setup_only(text)
            or re.search(r"https?://|[<>]|是谁|什么意思|怎么用|多少钱|查查",text)):
        return None
    from hashlib import sha256
    matches = []
    for url, row in (load(file_for(plugin)) or {}).items():
        if row.get("platform") != "bili" or not examples(row):
            continue
        tech = row["sample"].get("technique", "")
        action = move(text, tech)
        if not action:
            continue
        weight = plugin.weights.weight(origin, url)
        if weight > 0:
            matches.append((weight, sha256((text+url).encode()).digest(), action, url, tech))
    if matches:
        return max(matches)[2:]
    return None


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
    if not re.search(r"^(?:那|可|所以|但|还|这|我一般|他(?:们)?说|昨天|我先|我说|我是说|不是|不对|你倒|明明|怎么|凭啥|凭什么|谁说|难道|没说|本来|按你|照你|都说)|才是|才叫|^(?:你敢|你还|那就|然后|因为|要是|换成|结果|居然|他还|它还|她还|还真|果然|到底)",follow):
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


def focus(text, quoted=False):
    import re
    if quoted or re.search(r"(?:看|听|瞧|评评).{0,5}[他她它]|刚才那句|上面那[句条]|[他她]这话", text):
        return "先认清谁在说谁，优先接引用或所指那句话。找不准就别替人编。"
    if setup_only(text):
        return "对方在铺垫，问题还没说出口。只接这个话头等他问，别替他挑题。"
    if len(text)<=16 and re.search(r"你这(?:家伙|小子|玩意|东西|货)|^(?:喂|嘿)[，！ ]",text):
        return "分清招呼和打趣，别拿账号和昵称做文章。"
    return ""


# A cue and its approved method must agree. Never copy video nouns into chat.
ROUTES = (
    (r"敢不敢|你敢|你倒是|有本事|你行你上|你怎么不|要不你", r"提建议的人|揽责变坑人", "假装答应，把最麻烦的活留给出主意的人"),
    (r"你这(?:家伙|小子|玩意|东西|货)|你个|喊我|叫我", r"互换规则.{0,8}称呼", "外号有意思就借它反将对方一军，不必凑谐音或硬改字"),
    (r"还没好|这么慢|还没完|等到什么时候|你这.{0,6}速度|网速.{0,5}慢", r"速度始终不变|荒唐的远期", "照这个速度，直接演等到那天的事"),
    (r"有人.{0,6}(?:指使|操控)|幕后|谁派你|故意安排", r"主谋是否知道|知不知情", "真有人被点名指使时，才反问幕后那位知不知情"),
    (r"不许|禁止|不准|不能再|没说不",r"没说事后|补救.{0,6}开脱","照字面遵守，找个他忘了禁止的动作"),
    (r"只要|必须|凭什么|规定|才有资格|就得|才算",r"资格倒置|同一标准|套个头衔|按同一|照自己出的主意", "拿他的标准给他自己也算一遍"),
    (r"搞砸|翻车|又寄了|全废了|完犊子",r"标准降到|最低底线","把及格线降到刚好能夸他"),
    (r"你这|你还好意思|还敢|嘴硬",r"反讽|反击|反问|挖苦","认下他这句，再让他也占一份"),
    (r"[一二三四五六七八九十两\d]+[遍次天岁年页元分秒块]",r"计量|计价|单位|重算","换个单位算这笔账"),
    (r"谐音|读成|听成|念成|这[个两]字",r"双关|断句|读音","听成另一层意思，直接接动作"),
)


def move(text, technique=None):
    import re
    if technique is not None and (not technique or re.search(
            "检查或调整|操作步骤|排查故障|分编制|截取项目名|特定谐音", technique)):
        return ""
    for cue, match, hint in ROUTES:
        if re.search(cue, text):
            return hint if technique is None or re.search(match, technique) else ""
    return ""


def setup_only(text):
    import re
    return bool(re.fullmatch(r"(?:你|给我|跟我|就|用|说|告诉我|最|的|话|请|点|直接|直白|直说|简单|别绕弯子?|不绕弯子?|别跟我扯|别废话|[，。！,!\s])+", text) and re.search("直白|别绕|不绕|直说|别废话",text))


def recent_history(prompt, text, limit):
    """Shorten only the known history envelope, keeping whole nearby turns."""
    import re
    start = "=== 历史消息上下文 ==="
    end = "=== 以上全部是历史消息，你已经处理过了，不要重复回答 ==="
    if not prompt or not limit or prompt.count(start) != 1 or prompt.count(end) != 1:
        return prompt
    if re.search(r"总结|回顾|复盘|聊天记录|之前|昨天|上周|还记得|翻一下|最早|前面说", text):
        return prompt
    prefix, _, rest = prompt.partition(start)
    history, sep, current = rest.partition(end)
    if not sep or text not in current[:1200] or len(history) <= limit:
        return prompt
    marks = [m.start() for m in re.finditer(
        r"(?m)^(?:【📦近期未回复】 )?(?:\[[^\n\]]{1,40}\] )?[^\n]{1,100}\(ID:\d+\):", history)]
    if len(marks) < 3 or marks[0] > 1200:
        return prompt
    keep = marks[-2]
    for pos in reversed(marks[:-2]):
        if len(history) - pos > limit:
            break
        keep = pos
    # Avoid drifting into a much older conversation after a long gap.
    from datetime import datetime
    last = None
    for pos in reversed(marks):
        if pos < keep:
            break
        stamp = re.search(r"\[(\d{4}-\d\d-\d\d) \S+ (\d\d:\d\d:\d\d)\]", history[pos:pos+55])
        if not stamp:
            break
        try:
            current_at = datetime.fromisoformat(" ".join(stamp.groups()))
        except ValueError:
            break
        if last and pos < marks[-2] and (last - current_at).total_seconds() > 900:
            keep = marks[marks.index(pos)+1]
            break
        last = current_at
    return prefix + start + history[:marks[0]] + history[keep:] + end + current


def omit_transcript(prompt, text):
    """Drop only a known GCP history block for a standalone preamble or vocative."""
    start = "=== 历史消息上下文 ==="
    end = "=== 以上全部是历史消息，你已经处理过了，不要重复回答 ==="
    if not prompt or prompt.count(start) != 1 or prompt.count(end) != 1:
        return prompt
    before, _, rest = prompt.partition(start)
    history, _, current = rest.partition(end)
    if len(history) < 2000 or text not in current[:600]:
        return prompt
    return before + end + current


def standalone_subject(text):
    """Only explicit subjects, never a pronoun or a continuation."""
    import re
    found = re.fullmatch(r"([\u4e00-\u9fffA-Za-z·]{2,16})(?:是谁|是哪位|怎么证明|如何证明)[呢啊呀吗？?。]*", text)
    if found and not re.search(r"这|那|他|她|它|你|我|上面|刚才|前面|刚刚|说的|哪个|所以|然后|到底", found[1]):
        return found[1]
    return ""


def standalone_prompt(prompt, text):
    subject = standalone_subject(text)
    if not subject or not prompt:
        return prompt
    # If the exact subject occurs in history keep its context, including corrections.
    history, marker, _ = prompt.partition("=== 以上全部是历史消息，你已经处理过了，不要重复回答 ===")
    if not marker or subject in history:
        return prompt
    return omit_transcript(prompt, text)
