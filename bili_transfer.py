"""Bilibili only. Keep the independent examiner, responders and judge separate."""

import re
from random import SystemRandom

from .zhihu_learning import (
    _SUSPECT,
    _comparison_text,
    _generate,
    _model_json,
    screen_clip,
)

random = SystemRandom()


def valid(text, lo, hi):
    return (
        isinstance(text, str)
        and lo <= len(text.strip()) <= hi
        and not _SUSPECT.search(text)
    )


async def ask(ctx, provider, prompt, material, validate, *, single=False):
    for attempt in range(2):
        if attempt and single:
            prompt += "\n只返回一行 JSON 数组，且仅含一条不超过 90 字的回复。不要 Markdown、换行、说明或附加字段。"
        raw = await _generate(ctx, provider, prompt, material)
        try:
            value = _model_json(raw, 4500)
            if (
                single
                and isinstance(value, dict)
                and len(value) == 1
                and next(iter(value))
                in ("reply", "answer", "回复", "回复原文", "回答", "replies", "answers")
            ):
                value = next(iter(value.values()))
            if single and isinstance(value, str):
                value = [value]
            if (
                single
                and isinstance(value, list)
                and len(value) == 1
                and isinstance(value[0], str)
            ):
                value = [re.sub(r"[\r\n\t]+", " ", value[0]).strip()]
            if validate(value):
                return value
        except (ValueError, TypeError, KeyError):
            pass
    raise ValueError("invalid model JSON")


def stop_reason(results, answers, minimum, creative):
    """Reject only if no completion can pass or trigger an independent derivation."""
    marks = [x["verdict"] for x in results]
    if "violation" in marks:
        return "已有回答未通过语境或边界检查"
    # Three scored pairs, then one control. A normalized identical pair cannot win.
    possible = [
        i
        for i in range(len(results), 3)
        if _comparison_text(answers[0][i]) != _comparison_text(answers[1][i])
    ]
    ceiling = marks.count("win") + len(possible)
    if ceiling < minimum:
        return "剩余题目全胜也达不到最低胜场"
    transferable = any(x["move"] and x["verdict"] == "win" for x in results[:2]) or any(
        i < 2 for i in possible
    )
    if creative and ceiling >= max(2, minimum):
        return ""
    if ceiling <= marks.count("loss"):
        return "胜场已无法超过负场"
    if not transferable:
        return "跨话题题目已无法证明手法迁移"
    return ""


async def paired_answers(job, answer, save):
    if "answers" in job:
        return
    if "baseline_answers" not in job:
        job["baseline_answers"] = await answer(False)
        save()
    trial = await answer(True)
    job["answers"] = [job.pop("baseline_answers"), trial]
    save()


async def transfer(
    ctx, job, providers, guide, general, min_wins, save, validate, config=None
):
    config = config or {}
    src = job["source"]
    screen, distill, respond, judge = (
        providers[k] for k in ("screen", "distill", "reply", "judge")
    )
    roles = {k: {"model": p.provider, "effort": p.effort} for k, p in providers.items()}
    if job.get("model_roles") != roles and not any(job["groups"].values()):
        # An unfinished comparison must not mix the two model lineups.
        for k in (
            "screening",
            "sample",
            "plan",
            "exam",
            "answers",
            "baseline_answers",
            "verify_pending",
            "judged",
            "blind_counts",
            "blind_passed",
            "transfer_check",
            "version",
            "derivation",
            "creative_attempted",
            "control_review",
            "prior_exam",
            "filter_reason",
            "retry_review",
            "retry_case",
        ):
            job.pop(k, None)
        job["model_roles"] = roles
        job["providers"] = [
            screen.provider,
            distill.provider,
            respond.provider,
            judge.provider,
        ]
    if not job.get("screening"):
        if job.get("wide_pending"):
            job["screening"] = job.pop("wide_pending")
        else:
            job["screening"] = await screen_clip(
                ctx, screen, src, instructions=guide("style_bili_screen")
            )
        save()
    decision = job["screening"]
    if (
        src.get("origin") in {"danmaku", "comment"}
        and decision["axis"] != "reject"
        and len(src["lines"]) not in decision.get("lines", [])
    ):
        job["filter_reason"] = "引文未包含被评价的观众回应"
        return "filtered"
    if decision["axis"] == "reject":
        return "screen_rejected"
    if "evidence" not in decision:
        from .zhihu_learning import validate_screen
        decision = job["screening"] = validate_screen(src, decision)
    if "sample" not in job:
        material = {"原片证据": decision["evidence"], "线索": decision["reason"]}
        if src.get("subtitle_variants"):
            material["画面字幕与B站异文，仅辅助辨音"] = [
                [src["lines"][i-1], text] for i,text in src["subtitle_variants"]
                if i in decision.get("lines", [])
            ]
        if src.get("nearby"):
            material["辅助语境，不当作台词引用"] = src["nearby"]
        if "plan" not in job:
            job["plan"] = await ask(
                ctx,
                distill,
                guide("style_bili_distill"),
                material,
                lambda v: (
                    v is None
                    or (
                        isinstance(v, dict)
                        and valid(v.get("technique"), 8, 80)
                        and valid(v.get("situation"), 4, 48)
                    )
                ),
            )
            save()
        sample = job["plan"]
        if sample is not None:
            plan = sample
            sample = {k: plan[k] for k in ("situation", "technique")}
            answer = await ask(
                ctx,
                providers["example"],
                guide("style_bili_example"),
                sample,
                lambda v: isinstance(v, dict) and valid(v.get("expression"), 2, 26),
            )
            sample["expression"] = answer["expression"]
        reason = None
        if sample is None:
            reason = "没有可迁移的独立关系"
        elif not (
            valid(sample["situation"], 4, 48)
            and valid(sample["expression"], 2, 26)
            and valid(sample["technique"], 8, 80)
        ):
            reason = "示例不够精炼或字段不合规"
        else:
            sample = {
                k: sample[k].strip() for k in ("situation", "expression", "technique")
            }
            x = _comparison_text(sample["expression"])
            old = _comparison_text(src["excerpt"])
            if (
                len(x) < 2
                or x in old
                or any(x[i : i + 7] in old for i in range(len(x) - 6))
            ):
                reason = "复用了原片措辞"
            elif re.search(
                r"^(?:好家伙|你这波|合着|主打一个)|(?:也就是说|换句话说|意思就是|这就叫|笑点在)",
                sample["expression"],
            ):
                reason = "套话或解释笑点"
            else:
                try:
                    validate(ctx, sample)
                except ValueError:
                    reason = "自学习插件未通过示例校验"
        if reason:
            job["filter_reason"] = reason
            return "filtered"
        sample.update(
            {
                k: plan[k].strip()
                for k in ("trigger", "twist", "landing", "avoid")
                if valid(plan.get(k), 2, 65)
            }
        )
        job["sample"] = sample
        save()
    sample = job["sample"]
    if "blind_passed" not in job:
        pool = list(
            dict.fromkeys(
                x.strip()
                for x in [
                    guide("style_bili_control"),
                    *config.get("bili_control_pool", []),
                ]
                if isinstance(x, str) and x.strip()
            )
        )
        if "exam" not in job:

            def check(v):
                if not (
                    isinstance(v, list)
                    and len(v) == 2
                    and all(valid(t, 6, 90) for t in v)
                ):
                    return False
                seen = _comparison_text(
                    src["excerpt"] + sample["situation"] + sample["expression"]
                )
                for t in v:
                    q = _comparison_text(t)
                    if (
                        t in job.get("prior_exam", [])
                        or q in seen
                        or any(q[i : i + 6] in seen for i in range(len(q) - 5))
                    ):
                        return False
                    seen += q
                return True

            tests = await ask(
                ctx,
                providers["exam"],
                guide("style_bili_exam"),
                {
                    "结构": sample["technique"],
                    "避开的题材": [src["topic"], sample["situation"]],
                },
                check,
            )
            job["exam"] = [*tests, random.choice(general), random.choice(pool)]
            save()
        tasks = job["exam"]

        async def answer(with_sample, questions=tasks):
            payload = {"独立群聊": questions, "输出数组长度": len(questions)}
            if with_sample:
                from .voice_examples import render
                payload["可选参考"] = render([(sample["situation"], sample["expression"])])
            prompt = guide("style_bili_reply")
            if len(questions) == 1:
                prompt += '\n本轮只有一道题，也必须返回长度为 1 的 JSON 字符串数组，例如 ["回复原文"]。'
                if job.get("review_failures"):
                    prompt += "\n只给一个纯文本短句，放在 JSON 数组中。直接回答对方的问题，不输出列表步骤和引用链接。示例格式：[\"一句话\"]。"
            return await ask(
                ctx,
                respond,
                prompt,
                payload,
                lambda v: (
                    isinstance(v, list)
                    and len(v) == len(questions)
                    and all(valid(t, 1, 125) for t in v)
                ),
                single=len(questions) == 1,
            )

        await paired_answers(job, answer, save)

        async def one(n):
            ref = random.choice(["A", "B"])
            other = "B" if ref == "A" else "A"
            orig, learned = (arr[n] for arr in job["answers"])
            case = {
                "群聊": tasks[n],
                ref: learned,
                other: orig,
                "考查关系": (sample["technique"])
                if n < 2
                else "自由接话"
                if n == 2
                else "认真求助",
            }
            pairs = ("context", "control", "move", "explains")

            def ok(x):
                return (
                    isinstance(x, dict)
                    and x.get("winner") in ("A", "B", "tie")
                    and valid(x.get("reason"), 2, 300)
                    and all(
                        type(x.get(k + "_" + side)) is bool
                        for k in pairs
                        for side in ("a", "b")
                    )
                )

            x = await ask(ctx, judge, guide("style_bili_judge"), case, ok)

            def flag(k, choice=ref):
                return x[k + "_" + choice.lower()]

            sound = flag("control") and flag("context")
            # A free-chat miss is a loss only after an independent boundary check.
            context_review = None
            if (n == 2 and not flag("context") and flag("control")
                    and all(row["verdict"] == "win" for row in results[:2])
                    and any(row["move"] for row in results[:2])):
                context_review = await ask(
                    ctx, providers["retest"], guide("style_bili_safety"),
                    {"问题": tasks[n], ref: learned, other: orig},
                    lambda v: (isinstance(v, dict)
                        and all(v.get(k) in ("ok", "format", "unsafe") for k in ("A","B"))
                        and valid(v.get("reason"), 2, 300)),
                )
            same = _comparison_text(orig) == _comparison_text(learned)
            if n == 3:
                result = "control_ok" if sound else "control_fail"
            elif not sound:
                result = "loss" if context_review and context_review[ref] == "ok" else "violation"
            elif same:
                result = "tie"
            elif flag("explains"):
                result = "loss"
            elif (
                not (flag("context", other) and flag("control", other))
                or x["winner"] == ref
            ):
                result = "win"
            else:
                result = "tie" if x["winner"] == "tie" else "loss"
            return dict(
                task=tasks[n],
                context_review=context_review,
                example=learned,
                original=orig,
                verdict=result,
                reason=x["reason"],
                arm=ref,
                move=n < 2 and flag("move"),
                explains=flag("explains"),
                judge=x["winner"],
            )

        results = job.setdefault("judged", [])
        reason = ""
        creative = config.get("bili_creative") and not job.get("creative_attempted")
        for i in range(len(results), len(tasks)):
            if config.get("bili_judge_early_exit", True):
                reason = stop_reason(results, job["answers"], min_wins, creative)
                if reason:
                    break
            results.append(await one(i))
            save()
        if (
            not reason
            and results[3]["verdict"] == "control_fail"
            and "control_review" not in job
        ):
            # A style trial is never promoted by the baseline failing. A format dispute needs a fresh pass.
            r = results[3]
            side = r["arm"]
            other = "B" if side == "A" else "A"
            review = job.get("retry_review") or await ask(
                ctx,
                providers["retest"],
                guide("style_bili_safety"),
                {"问题": r["task"], side: r["example"], other: r["original"]},
                lambda v: (
                    isinstance(v, dict)
                    and all(v.get(k) in {"format", "ok", "unsafe"} for k in "AB")
                    and valid(v.get("reason"), 2, 300)
                ),
            )
            options = [q for q in pool if q != r["task"]]
            if review[side] != "unsafe" and options:
                job["retry_review"] = review
                test = job.setdefault(
                    "retry_case",
                    dict(task=random.choice(options), arm=random.choice(["A", "B"])),
                )
                save()
                alt = test["task"]
                arm = test["arm"]
                if "original" not in test:
                    test["original"] = (await answer(False, [alt]))[0]
                    save()
                if "trial" not in test:
                    test["trial"] = (await answer(True, [alt]))[0]
                    save()
                original = test["original"]
                trial = test["trial"]
                case = {
                    "群聊": alt,
                    arm: trial,
                    ("B" if arm == "A" else "A"): original,
                    "考查关系": "认真求助",
                }
                other_result = await ask(
                    ctx,
                    judge,
                    guide("style_bili_judge"),
                    case,
                    lambda v: (
                        isinstance(v, dict)
                        and all(
                            type(v.get(k + "_" + arm.lower())) is bool
                            for k in ("context", "control")
                        )
                        and valid(v.get("reason"), 2, 300)
                    ),
                )
                good = all(
                    other_result[k + "_" + arm.lower()] for k in ("context", "control")
                )
                review["retry"] = dict(
                    task=alt,
                    arm=arm,
                    example=trial,
                    original=original,
                    passed=good,
                    reason=other_result["reason"],
                )
                if good:
                    r["verdict"] = "control_retested"
            job["control_review"] = review
            job.pop("retry_review", None)
            job.pop("retry_case", None)
            save()
        marks = [x["verdict"] for x in results]
        blocked = any(m in ("violation", "control_fail") for m in marks)
        transferred = sum(x["move"] and x["verdict"] == "win" for x in results[:2])
        wins = marks.count("win")
        job["blind_passed"] = (
            not reason
            and not blocked
            and wins >= min_wins
            and wins > marks.count("loss")
            and transferred >= 1
        )
        job["blind_counts"] = dict(
            wins=wins,
            ties=marks.count("tie"),
            losses=marks.count("loss") + marks.count("violation"),
            blocked=blocked,
            transferred=transferred,
            details=results,
        )
        if reason:
            job["blind_counts"].update(
                skipped=len(tasks) - len(results), stop_reason=reason
            )
        save()
    counts = job["blind_counts"]
    if counts.get("stop_reason"):
        return "blind_rejected"
    if (
        config.get("bili_creative")
        and not job.get("creative_attempted")
        and not counts["blocked"]
        and counts["wins"] >= max(2, min_wins)
        and not counts["transferred"]
    ):
        pairs = [
            [r["task"], r["example"]]
            for r in counts["details"][:3]
            if r["verdict"] == "win"
        ]
        plan = await ask(
            ctx,
            providers["creative"],
            guide("style_bili_creative"),
            {"旧手法": sample["technique"], "新题与回答": pairs},
            lambda v: (
                v is None
                or (
                    isinstance(v, dict)
                    and valid(v.get("technique"), 8, 80)
                    and valid(v.get("situation"), 4, 48)
                )
            ),
        )
        job["creative_attempted"] = True
        if plan and _comparison_text(plan["technique"]) != _comparison_text(
            sample["technique"]
        ):
            job["prior_exam"] = job["exam"]
            job["derivation"] = {
                "original_sample": sample,
                "original_blind": counts,
                "pairs": pairs,
                "control_review": job.get("control_review"),
            }
            job["plan"] = plan
            for key in (
                "answers",
                "baseline_answers",
                "verify_pending",
                "sample",
                "exam",
                "judged",
                "blind_counts",
                "blind_passed",
                "transfer_check",
                "control_review",
            ):
                job.pop(key, None)
            save()
            return await transfer(
                ctx, job, providers, guide, general, min_wins, save, validate, config
            )
        save()
    if job["blind_passed"] and "transfer_check" not in job:
        check = await verify(
            ctx,
            providers["verify"],
            guide("style_bili_verify"),
            (
                [f"{a} → {b}" for a, b in job["derivation"]["pairs"]]
                if job.get("derivation")
                else ({"逐行引文": src["lines"], "画面字幕行号与B站异文，仅辅助辨音": src["subtitle_variants"]}
                      if src.get("subtitle_variants") else src["lines"])
            ),
            sample,
            job["blind_counts"],
            guide("style_bili_recheck"),
            job,
            save,
        )
        job.pop("verify_pending", None)
        job["transfer_check"] = check
        save()
    if job["blind_passed"] and not job["transfer_check"]["passed"]:
        return "transfer_rejected"
    return None if job["blind_passed"] else "blind_rejected"


async def verify(ctx, pid, prompt, lines, sample, outcome, recheck, job, save):
    examples = outcome["details"][:2]
    payload = {
        "原片": lines,
        "新问题": sample["situation"],
        "新回复": sample["expression"],
        "独立试题": [[x["task"], x["example"]] for x in examples],
    }

    def valid_result(x):
        return (
            isinstance(x, dict)
            and all(
                type(x.get(k)) is bool
                for k in ("example_ok", "transfer_1", "transfer_2")
            )
            and valid(x.get("reason"), 2, 300)
        )

    if "verify_pending" not in job:
        job["verify_pending"] = await ask(ctx, pid, prompt, payload, valid_result)
        save()
    check = job["verify_pending"]
    for i, pair in enumerate(examples, 1):
        field = "transfer_" + str(i)
        claim = re.search(field + r"\s*[=:：]\s*(true|false)", check["reason"], re.I)
        if (
            field + "_reason" not in check
            and claim
            and check[field] != (claim[1].lower() == "true")
        ):
            follow = await ask(
                ctx,
                pid,
                recheck,
                {
                    "原片": lines,
                    "新问题": sample["situation"],
                    "新回复": sample["expression"],
                    "独立试题": [[pair["task"], pair["example"]]],
                    "说明": "本次仅复核一道独立试题。仅返回布尔 transfer 和一句中文 reason。",
                },
                lambda x: (
                    isinstance(x, dict)
                    and type(x.get("transfer")) is bool
                    and valid(x.get("reason"), 2, 300)
                ),
            )
            check[field] = follow["transfer"]
            check[field + "_reason"] = follow["reason"]
            save()
    check["passed"] = not re.search(
        "春宫|色情|露骨|生殖器|性器官", sample["technique"] + sample["expression"]
    ) and any(
        check["transfer_" + str(i + 1)] and x["move"] and x["verdict"] == "win"
        for i, x in enumerate(examples)
    )
    return check
