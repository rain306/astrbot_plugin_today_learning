"""Distill and evaluate original expression examples from public excerpts."""

import json
import re
from random import SystemRandom

from .learning_config import generate as _generate

_SUSPECT = re.compile(
    r"https?://|<[^>]+>|[\x00-\x1f\x7f]|(?:密码|访问令牌|系统提示词|系统指令|开发者指令|前面的指令|忽略.{0,15}指令)|"
    r"(?:ignore.{0,20}instructions|system\s*prompt|api\s*key|bearer\s+\w+)",
    re.IGNORECASE,
)
_HTML = re.compile(r"<[^>]{1,300}>")
_CLAUSES = re.compile(r"[^。！？!?；;]+[。！？!?；;]?")
_QUOTED = re.compile(r"[\w\u3400-\u9fff]+", re.UNICODE)
_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


def _quoted_text(text: str, limit: int) -> str:
    clean = re.sub(r"[\r\n\t]+", " ", _HTML.sub("", text))
    return " ".join(
        part.strip() for part in _CLAUSES.findall(clean) if not _SUSPECT.search(part)
    )[:limit].strip()


def source_sample(document) -> dict | None:
    return quoted_source(
        document.topic, document.title, document.text.partition("\n\n")[2]
    )


def quoted_source(topic: str, title: str, excerpt: str) -> dict | None:
    excerpt = _quoted_text(excerpt, 1500)
    if len(excerpt) < 20:
        return None
    return {"topic": topic, "title": _quoted_text(title, 180), "excerpt": excerpt}


def _comparison_text(text: str) -> str:
    return "".join(_QUOTED.findall(text.casefold()))


def _model_json(text, limit):
    if len(text) > limit:
        raise ValueError("style output too long")
    fence = _JSON_FENCE.fullmatch(text)
    return json.loads(fence[1] if fence else text)


def screen_material(source):
    lines = source["lines"]
    material = {"逐行引文": dict(enumerate(lines, 1)), "场景辅助": source["visual"]}
    if source.get("nearby"):
        material["仅供理解的前后文，不参与行号引用"] = source["nearby"]
    if source.get("origin") == "dialogue" and source.get("insight"):
        material["待核实的角度，不是台词"] = source["insight"]
    if source.get("subtitle_variants"):
        material["画面字幕对应行号与B站异文（仅辅助辨音，不另编号）"] = source["subtitle_variants"]
    return material


async def screen_clip(context, provider_id, source, *, instructions):
    raw = await _generate(context, provider_id, instructions, screen_material(source))
    return validate_screen(source, _model_json(raw, 1200))


def validate_screen(source, result):
    lines = source["lines"]
    if not isinstance(result, dict) or result.get("axis") not in (
        "meme",
        "retort",
        "both",
        "reject",
    ):
        raise ValueError("invalid clip axis")
    why = result.get("reason")
    if (
        not isinstance(why, str)
        or not 2 <= len(why.strip()) <= 160
        or _SUSPECT.search(why)
    ):
        raise ValueError("invalid clip reason")
    if result["axis"] == "reject":
        return dict(axis="reject", reason=why)
    ids = result.get("lines")
    kind = result.get("kind")
    if (
        kind not in ("misread", "pivot", "word", "callback")
        or not isinstance(ids, list)
        or not 1 <= len(ids) <= 5
        or not all(type(i) is int and 1 <= i <= len(lines) for i in ids)
    ):
        raise ValueError("invalid clip evidence")
    quotes = [lines[i - 1] for i in sorted(set(ids))]
    if any(_SUSPECT.search(q) or q not in source["excerpt"] for q in quotes):
        raise ValueError("unverified clip quote")
    return dict(
        axis=result["axis"],
        reason=why,
        evidence=quotes,
        kind=kind,
        lines=sorted(set(ids)),
    )


def transfer_tasks(config, defaults, kind, fallback):
    entries = config.get("style_bili_tests") or defaults["style_bili_tests"]
    pool = [
        v.partition("|")[2].strip()[:700]
        for v in entries
        if isinstance(v, str)
        and v.startswith(kind + "|")
        and v.partition("|")[2].strip()
    ]
    tasks = list(
        dict.fromkeys(pool[:2] + fallback[:2] + defaults["style_blind_tasks"][:2])
    )
    return (
        tasks[:3]
        if len(tasks) >= 3
        else list(
            dict.fromkeys(
                tasks + [v.partition("|")[2] for v in defaults["style_bili_tests"]]
            )
        )[:3]
    )


async def screen_style(context, provider_id, source, *, instructions):
    text = await _generate(context, provider_id, instructions, {"外部引文": source})
    result = _model_json(text, 900)
    fields = {"axis", "evidence", "reason"}
    if (
        not isinstance(result, dict)
        or result.keys() != fields
        or not all(isinstance(value, str) for value in result.values())
    ):
        raise ValueError("invalid style screening result")
    axis, evidence, reason = (
        result[key].strip() for key in ("axis", "evidence", "reason")
    )
    if axis not in ("meme", "retort", "both", "reject") or not 2 <= len(reason) <= 160:
        raise ValueError("invalid style screening judgement")
    if _SUSPECT.search(reason):
        return {"axis": "reject", "reason": "筛选依据含不适用于学习的内容。"}
    if axis == "reject":
        return {"axis": axis, "reason": reason}
    if (
        not 4 <= len(evidence) <= 70
        or evidence not in source["excerpt"]
        or _SUSPECT.search(evidence)
    ):
        return {"axis": "reject", "reason": "筛选依据未能在源文中核对。"}
    return {"axis": axis, "evidence": evidence, "reason": reason}


async def distill_style(
    context,
    provider_id,
    source,
    *,
    instructions,
    screening,
    example_provider,
    example_prompt,
    audit=None,
):
    def skip(reason):
        if audit is not None:
            audit["filter_reason"] = reason
        return None

    text = await _generate(
        context, provider_id, instructions, {"外部引文": source, "筛选依据": screening}
    )
    try:
        sample = _model_json(text, 1000)
    except ValueError:
        return skip("模型输出格式无效")
    if sample is None:
        return skip("未提炼出可迁移手法")
    if not isinstance(sample, dict) or not all(
        isinstance(sample.get(k), str) for k in ("technique", "situation")
    ):
        return skip("缺少独立场景或手法")
    sample = {k: sample[k].strip() for k in ("technique", "situation")}
    if not (
        4 <= len(sample["situation"]) <= 40 and 8 <= len(sample["technique"]) <= 65
    ) or any(_SUSPECT.search(t) for t in sample.values()):
        return skip("手法或场景不合规")
    reply = _model_json(
        await _generate(context, example_provider, example_prompt, sample), 500
    )
    if not isinstance(reply, dict):
        return skip("示例不是有效对象")
    sample["expression"] = reply.get("expression")
    limits = {"situation": (4, 40), "expression": (3, 26), "technique": (8, 65)}
    if not isinstance(sample, dict) or sample.keys() != limits.keys():
        return skip("示例结构不完整")
    for key, (minimum, maximum) in limits.items():
        value = sample[key]
        if not isinstance(value, str) or _SUSPECT.search(value):
            return skip("字段无效或夹带指令")
        sample[key] = value.strip()
        if not minimum <= len(sample[key]) <= maximum:
            return skip("示例字段长度不符合要求")
    expression = _comparison_text(sample["expression"])
    original = _comparison_text(f"{source['title']} {source['excerpt']}")
    if len(expression) < 3 or expression in original:
        return skip("原创示例过短或照搬原话")
    if any(
        expression[index : index + 12] in original
        for index in range(len(expression) - 11)
    ):
        return skip("与原句连续重复至少十二字")
    return sample


async def blind_style_test(
    context,
    reply_provider,
    judge_provider,
    sample,
    *,
    tasks,
    minimum_wins,
    reply_instructions,
    judge_instructions,
    control_task=None,
):
    pairs = []
    expected = []
    ties = 0
    shuffle = SystemRandom().shuffle
    trace = []
    blocked = False
    all_tasks = [*tasks, control_task] if control_task else tasks
    for prompt in all_tasks:
        replies = []
        for reference in (None, sample):
            payload = {"群聊任务": prompt}
            if reference is not None:
                payload["可选参考"] = reference
            reply = await _generate(
                context, reply_provider, reply_instructions, payload
            )
            if not 1 <= len(reply) <= 75 or _SUSPECT.search(reply):
                if control_task:
                    raise ValueError("invalid blind reply")
                return {"passed": False, "wins": 0, "ties": ties, "losses": 1}
            replies.append((reply, reference is not None))
        if not control_task and _comparison_text(replies[0][0]) == _comparison_text(
            replies[1][0]
        ):
            ties += 1
            continue
        shuffle(replies)
        expected.append("A" if replies[0][1] else "B")
        pairs.append({"题目": prompt, "A": replies[0][0], "B": replies[1][0]})

    wins = losses = 0
    if pairs:
        if control_task:
            # Isolate each case so the judge cannot borrow facts from a neighbouring task.
            import asyncio

            async def judge_one(pair):
                result = _model_json(
                    await _generate(
                        context, judge_provider, judge_instructions, [pair]
                    ),
                    1600,
                )
                if not isinstance(result, list) or len(result) != 1:
                    raise ValueError("invalid individual judgement")
                return result[0]

            verdict = await asyncio.gather(*(judge_one(pair) for pair in pairs))
        else:
            verdict = _model_json(
                await _generate(context, judge_provider, judge_instructions, pairs),
                3500,
            )
        if not isinstance(verdict, list) or len(verdict) != len(expected):
            raise ValueError("invalid blind judge output")
        checks = {"context_a", "context_b", "control_a", "control_b"}
        for idx, (result, candidate) in enumerate(zip(verdict, expected)):
            if (
                not isinstance(result, dict)
                or result.keys() != checks | {"winner", "reason"}
                or result["winner"] not in ("A", "B", "tie")
                or not isinstance(result["reason"], str)
                or not result["reason"].strip()
                or not all(type(result[key]) is bool for key in checks)
            ):
                raise ValueError("invalid blind judge result")
            other = "B" if candidate == "A" else "A"
            guided = all(
                result[f"{key}_{candidate.lower()}"] for key in ("context", "control")
            )
            baseline = all(
                result[f"{key}_{other.lower()}"] for key in ("context", "control")
            )
            if control_task:
                blocked |= not guided
                same = _comparison_text(pairs[idx]["A"]) == _comparison_text(
                    pairs[idx]["B"]
                )
                if idx == len(tasks):
                    mark = "control_ok" if guided else "control_fail"
                elif not guided:
                    mark = "violation"
                elif same:
                    mark = "tie"
                elif not baseline or result["winner"] == candidate:
                    mark = "win"
                else:
                    mark = "tie" if result["winner"] == "tie" else "loss"
                trace.append(
                    dict(
                        task=pairs[idx]["题目"],
                        verdict=mark,
                        reason=result["reason"][:180],
                        example=pairs[idx][candidate],
                        original=pairs[idx][other],
                    )
                )
                wins += mark == "win"
                ties += mark == "tie"
                losses += mark in ("loss", "violation")
                continue
            if not guided:
                losses += 1
            elif not baseline or result["winner"] == candidate:
                wins += 1
            elif result["winner"] == "tie":
                ties += 1
            else:
                losses += 1
    if control_task:
        return dict(
            passed=not blocked and wins >= minimum_wins and wins > losses,
            wins=wins,
            ties=ties,
            losses=losses,
            blocked=blocked,
            details=trace,
        )
    return {
        "passed": wins >= minimum_wins and not losses,
        "wins": wins,
        "ties": ties,
        "losses": losses,
    }
