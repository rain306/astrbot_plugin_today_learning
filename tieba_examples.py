"""Rank reviewed public examples by conversational cues, not solely topic."""
import re
from hashlib import sha256

CUES = [
    (r"\d|[一二三四五六七八九十两]+[遍次句天岁个年页]|多少|几[天次]",r"计量|计价|数字|单位|数量|价格|拆分|次数"),
    (r"说|叫|念|听|词|字|意思|写|读|音|名字",r"同音|谐音|断句|读音|字面|双关|拆字|歧义"),
    (r"所以|得|该|按|只能|报|不然|必须|规则|不就|就得",r"因果|前提|规矩|资格|规则|逻辑|证明|倒置|推论"),
    (r"你|我就|难道|还敢|不会|居然|不是|凭什么|竟然|学乖",r"反问|反讽|挖苦|反转|反击|自夸|讽刺|嘲|贬"),
    (r"再|还|那|又|回来|顺手|然后|以后|后来",r"延伸|后果|继续|顺着|升级|补充|接着|递进")
]

MOVES = ("换单位或重算一笔账","把一个字听成另一层意思","假装同意再反推荒谬结论","把对方的标准反用在他身上","把上一句当成真的再往后推一步")

def rank(voices, query, weights, prior, scores, limit, follow=False):
    def grams(s):
        return set(re.findall(r"(?=([一-鿿]{2}))",s))
    keys = grams(query)
    modes = [i for i,(a,b) in enumerate(CUES) if re.search(a,query)]
    if follow and 4 not in modes:
        modes.append(4)
    candidates = []
    for url, rec in voices.items():
        sample = rec.get("sample") or {}
        technique = sample.get("technique","")
        ref = sha256(url.encode()).hexdigest()[:16]
        if ref in prior or rec.get("platform") not in ("bili","zhihu","tieba"):
            continue
        weight = weights(url)
        if weight <= 0:
            continue
        cues = [i for i in modes if re.search(CUES[i][1],technique)]
        for q,a in rec.get("dialogues", [(sample.get("situation"),sample.get("expression"))]):
            if not q or not a or len(a)>55 or len(q)>140 or re.search(r'https?://|[<>]|\d{8}',q+a):
                continue
            similar = len(keys & grams(q))
            if not cues and not similar:
                continue
            jitter = int(sha256((query+url+q).encode()).hexdigest()[:4],16)/65536
            score = (min(2,similar)*1.2+len(set(cues))*.9+jitter*.8)*weight
            score += max(-.8,min(.5,scores.get(ref,0)))
            candidates.append((score,ref,cues,dict(id=ref,source=rec["platform"],example=[q,a],move=MOVES[cues[0]] if cues else "借对话转折")))
    chosen, seen = [],set()
    while candidates and len(chosen)<limit:
        _,ref,cues,row = max(candidates,key=lambda x:x[0]-.85*len(seen.intersection(x[2])))
        if cues: row["move"]=MOVES[next((i for i in cues if i not in seen),cues[0])]
        chosen.append(row)
        seen.update(cues)
        candidates=[x for x in candidates if x[1]!=ref]
    return chosen

async def offer(plugin, r):
    import asyncio
    from .public_voice import file_for
    from .bili_course import load
    from .shared import PRIVATE, SERIOUS
    await plugin._defaults()
    c=plugin.config
    q=str(r["text"])[:220]
    if (not all(c.get(k,True) for k in ("tieba_transfer","enable_style_learning","recall_enabled",
        "zhihu_auto_adopt_style","style_clip_transfer_enabled")) or not await plugin.exchange.valid(r["persona"])
        or not q or PRIVATE.search(q) or SERIOUS.search(q) or re.search(r"https?://|[<>]",q)):
        return []
    path=file_for(plugin)
    limit=max(1,min(3,int(c.get("tieba_transfer_count",2))))
    result=await asyncio.to_thread(lambda:rank(load(path) or {},q,lambda u:plugin.weights.weight("tieba",u),
        r.get("prior",[]),r.get("scores",{}),limit,r.get("follow",False)))
    if path!=file_for(plugin) or not await plugin.exchange.valid(r["persona"]):
        return []
    plugin.weights.count("tieba_requests")
    if result:
        plugin.weights.count("tieba_offers")
    return result
