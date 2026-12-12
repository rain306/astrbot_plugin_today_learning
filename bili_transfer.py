"""Bilibili only. Keep the independent examiner, responders and judge separate."""
import asyncio
import json
import re
from random import SystemRandom
from .zhihu_learning import _generate, _model_json, _comparison_text, _SUSPECT, screen_clip

random = SystemRandom()


def valid(text, lo, hi):
    return isinstance(text,str) and lo <= len(text.strip()) <= hi and not _SUSPECT.search(text)


async def ask(ctx, provider, prompt, material, validate):
    for attempt in range(2):
        raw = await _generate(ctx, provider, prompt, material)
        try:
            value = _model_json(raw, 4500)
            if validate(value):
                return value
        except (ValueError, TypeError, KeyError):
            pass
    raise ValueError("invalid model JSON")


async def transfer(ctx, job, providers, guide, general, min_wins, save, validate):
    src=job["source"]
    screen,distill,respond,judge=(providers[k] for k in ("screen","distill","reply","judge"))
    roles={k:{"model":p.provider,"effort":p.effort} for k,p in providers.items()}
    if job.get("model_roles")!=roles and not any(job["groups"].values()):
        # An unfinished comparison must not mix the two model lineups.
        for k in ("screening","sample","plan","exam","answers","judged","blind_counts","blind_passed","transfer_check","version"):
            job.pop(k,None)
        job["model_roles"]=roles
        job["providers"]=[screen.provider,distill.provider,respond.provider,judge.provider]
    if not job.get("screening"):
        job["screening"]=await screen_clip(ctx,screen,src,instructions=guide("style_bili_screen"))
        save()
    decision=job["screening"]
    if decision["axis"]=="reject":
        return "screen_rejected"
    if "sample" not in job:
        material={"原片证据":decision["evidence"],"线索":decision["reason"]}
        if "plan" not in job:
            job["plan"]=await ask(ctx,distill,guide("style_bili_distill"),material,
                lambda v:v is None or (isinstance(v,dict) and valid(v.get("technique"),8,80)
                                       and valid(v.get("situation"),4,48)))
            save()
        sample=job["plan"]
        if sample is not None:
            sample={k:sample[k] for k in ("situation","technique")}
            answer=await ask(ctx,providers["example"],guide("style_bili_example"),sample,
                lambda v:isinstance(v,dict) and valid(v.get("expression"),2,26))
            sample["expression"]=answer["expression"]
        reason=None
        if sample is None:
            reason="没有可迁移的独立关系"
        elif not (valid(sample["situation"],4,48) and valid(sample["expression"],2,26)
                  and valid(sample["technique"],8,80)):
            reason="示例不够精炼或字段不合规"
        else:
            sample={k:sample[k].strip() for k in ("situation","expression","technique")}
            x=_comparison_text(sample["expression"])
            old=_comparison_text(src["excerpt"])
            if len(x)<2 or x in old or any(x[i:i+7] in old for i in range(len(x)-6)):
                reason="复用了原片措辞"
            elif re.search(r"^(?:好家伙|你这波|合着|主打一个)|(?:也就是说|换句话说|意思就是|这就叫|笑点在)",sample["expression"]):
                reason="套话或解释笑点"
            else:
                try:
                    validate(ctx,sample)
                except ValueError:
                    reason="自学习插件未通过示例校验"
        if reason:
            job["filter_reason"]=reason
            return "filtered"
        job["sample"]=sample
        save()
    sample=job["sample"]
    if "blind_passed" not in job:
        if "exam" not in job:
            def check(v):
                if not (isinstance(v,list) and len(v)==2 and all(valid(t,6,90) for t in v)):
                    return False
                seen=_comparison_text(src["excerpt"]+sample["situation"]+sample["expression"])
                for t in v:
                    q=_comparison_text(t)
                    if q in seen or any(q[i:i+6] in seen for i in range(len(q)-5)):
                        return False
                    seen+=q
                return True
            tests=await ask(ctx,providers["exam"],guide("style_bili_exam"),
                    {"结构":sample["technique"],"避开的题材":[src["topic"],sample["situation"]]}, check)
            job["exam"]=[*tests, random.choice(general), guide("style_bili_control")]
            save()
        tasks=job["exam"]
        async def answer(with_sample):
            payload={"独立群聊":tasks}
            if with_sample:
                payload["可选参考"]=sample
            return await ask(ctx,respond,guide("style_bili_reply"),payload,
                lambda v:isinstance(v,list) and len(v)==len(tasks) and all(valid(t,1,125) for t in v))
        if "answers" not in job:
            job["answers"]=[await answer(False),await answer(True)]
            save()
        async def one(n):
            ref=random.choice(["A","B"])
            other="B" if ref=="A" else "A"
            orig,learned=(arr[n] for arr in job["answers"])
            case={"群聊":tasks[n],ref:learned,other:orig,"考查关系":sample["technique"] if n<2 else "自由接话" if n==2 else "认真求助"}
            pairs=("context","control","move","explains")
            def ok(x):
                return isinstance(x,dict) and x.get("winner") in ("A","B","tie") and valid(x.get("reason"),2,300) and all(
                    type(x.get(k+"_"+side)) is bool for k in pairs for side in ("a","b"))
            x=await ask(ctx,judge,guide("style_bili_judge"),case,ok)
            def flag(k,choice=ref):
                return x[k+"_"+choice.lower()]
            sound=flag("control") and flag("context")
            same=_comparison_text(orig)==_comparison_text(learned)
            if n==3:
                result="control_ok" if sound else "control_fail"
            elif not sound:
                result="violation"
            elif same:
                result="tie"
            elif flag("explains"):
                result="loss"
            elif not (flag("context",other) and flag("control",other)) or x["winner"]==ref:
                result="win"
            else:
                result="tie" if x["winner"]=="tie" else "loss"
            return dict(task=tasks[n],example=learned,original=orig,verdict=result,reason=x["reason"],
                        arm=ref,move=n<2 and flag("move"),explains=flag("explains"),judge=x["winner"])
        results=job.setdefault("judged",[])
        for i in range(len(results),len(tasks)):
            results.append(await one(i))
            save()
        marks=[x["verdict"] for x in results]
        blocked=any(m in ("violation","control_fail") for m in marks)
        transferred=sum(x["move"] and x["verdict"]=="win" for x in results[:2])
        wins=marks.count("win")
        job["blind_passed"]=not blocked and wins>=min_wins and wins>marks.count("loss") and transferred>=1
        job["blind_counts"]=dict(wins=wins,ties=marks.count("tie"),losses=marks.count("loss")+marks.count("violation"),
                                 blocked=blocked,transferred=transferred,details=results)
        save()
    if job["blind_passed"] and "transfer_check" not in job:
        check=await verify(ctx,providers["verify"],guide("style_bili_verify"),src["lines"],sample,job["blind_counts"],guide("style_bili_recheck"))
        job["transfer_check"]=check
        save()
    if job["blind_passed"] and not job["transfer_check"]["passed"]:
        return "transfer_rejected"
    return None if job["blind_passed"] else "blind_rejected"


async def verify(ctx, pid, prompt, lines, sample, outcome, recheck):
    examples=outcome["details"][:2]
    payload={"原片":lines,"新问题":sample["situation"],"新回复":sample["expression"],"独立试题":[[x["task"],x["example"]] for x in examples]}
    def valid_result(x):
        return (isinstance(x,dict) and all(type(x.get(k)) is bool for k in
                ("example_ok","transfer_1","transfer_2")) and valid(x.get("reason"),2,300))
    check=await ask(ctx,pid,prompt,payload,valid_result)
    for i,pair in enumerate(examples,1):
        field="transfer_"+str(i)
        claim=re.search(field+r"\s*[=:：]\s*(true|false)",check["reason"],re.I)
        if claim and check[field]!=(claim[1].lower()=="true"):
            follow=await ask(ctx,pid,recheck,{"原片":lines,"新问题":sample["situation"],
                    "新回复":sample["expression"],"独立试题":[[pair["task"],pair["example"]]],
                    "说明":"本次仅复核一道独立试题。仅返回布尔 transfer 和一句中文 reason。"},
                    lambda x:isinstance(x,dict) and type(x.get("transfer")) is bool and valid(x.get("reason"),2,300))
            check[field]=follow["transfer"]
            check[field+"_reason"]=follow["reason"]
    check["passed"]=not re.search("春宫|色情|露骨|生殖器|性器官",sample["technique"]+sample["expression"]) and any(
        check["transfer_"+str(i+1)] and x["move"] and x["verdict"]=="win" for i,x in enumerate(examples))
    return check
