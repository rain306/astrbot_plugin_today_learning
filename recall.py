"""Read-only references. No path from a retrieved clip into auto-approval."""
import asyncio
from contextlib import closing
import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path

import numpy as np
from astrbot.api import logger
from .catalog import _atomic_text
from .clip_library import norm
from .zhihu_learning import _SUSPECT
from .bili_course import load

def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


def remember_tieba(directory, url, source):
    if not source or not re.fullmatch(r"https://tieba\.baidu\.com/p/\d+\?pid=\d+",url):
        return
    record = {k:source[k] for k in ("topic","title","excerpt")}
    record["url"]=url
    text=json.dumps(record,ensure_ascii=False)
    path=directory/"tieba-sources"/(digest(text)+".json")
    if not path.exists():
        _atomic_text(path,text)


def clean(s):
    text=re.sub(r"https?://\S+|@[\w.-]+|\d{6,}|[\w.-]+@[\w.-]+"," ",s)
    return " ".join(x for x in re.split(r"[\r\n]+",text) if not _SUSPECT.search(x)).strip()


def sections(base,forums):
    for p in (base/"documents").glob("*.md"):
        doc=p.read_text(encoding="utf-8-sig")
        meta,_,body=doc.partition("## 资料正文")
        if "- 平台：知乎\n" not in meta:
            continue
        match=re.search(r"来源：<(https://(?:www|zhuanlan)\.zhihu\.com/[^?>]+)",meta)
        if match:
            yield "zhihu",match[1],meta.splitlines()[0].lstrip("# "),body
    for p in (base/"tieba-sources").glob("*.json"):
        d=load(p)
        if d["topic"].removesuffix("吧") in forums:
            yield "tieba",d["url"],d["title"],d["excerpt"]
def material(base, forums):
    result={}
    for medium,url,title,text in sections(base,forums):
        title=clean(title)[:80]
        text=clean(text)
        for n in range(0,len(text),320):
            part=text[n:n+360].strip()
            if len(norm(part))<4:
                continue
            key=digest(json.dumps([medium,url,title,part],ensure_ascii=False))
            result[key]=(medium,url,title,part)
    return result


def vector(values):
    x=np.asarray(values,dtype=np.float32)
    if x.ndim!=1 or not x.size or not np.all(np.isfinite(x)) or not np.linalg.norm(x):
        raise ValueError("invalid vector")
    return x/np.linalg.norm(x)


class Recall:
    def __init__(self,plugin):
        self.plugin=plugin
        self.root=plugin.catalog.directory
        self.db=self.root/"corpus-vectors.sqlite3"
        self.job=None
        self.cache=None
        self.recent={}
        self.lock=asyncio.Semaphore(2)

    def start(self):
        if self.plugin.config.get("recall_enabled",True):
            self.job=asyncio.create_task(self.loop())

    async def stop(self):
        if self.job:
            self.job.cancel()
            await asyncio.gather(self.job,return_exceptions=True)

    async def model(self):
        name=self.plugin.config.get("recall_provider","")
        if not name:
            providers=self.plugin.context.get_all_embedding_providers()
            if not providers:raise ValueError("embedding unavailable")
            name=providers[0].provider_config["id"]
        provider=await self.plugin.context.provider_manager.get_provider_by_id(name)
        if not provider or not hasattr(provider,"get_embeddings"):
            raise ValueError("embedding unavailable")
        info=provider.provider_config
        return provider,digest(json.dumps([name, info.get("embedding_model"),info.get("embedding_dimensions")]))

    def open(self):
        db=sqlite3.connect(self.db,timeout=4)
        db.execute("CREATE TABLE IF NOT EXISTS vec (k TEXT,provider TEXT,v BLOB,PRIMARY KEY(k,provider))")
        return db

    def read(self,token,wanted):
        with closing(self.open()) as db:
            return {k:np.frombuffer(v,dtype=np.float32) for k,v in db.execute("select k,v from vec where provider=?",(token,)) if k in wanted}

    def write(self,batch):
        with closing(self.open()) as db,db:
            db.executemany("INSERT OR REPLACE INTO vec VALUES(?,?,?)",batch)

    def activate(self,token,rows,vectors):
        keys=[k for k in rows if k in vectors]
        if keys:
            self.cache=(token,[rows[k] for k in keys],np.stack([vectors[k] for k in keys]))
        else:
            self.cache=None

    async def refresh(self):
        if not self.plugin.context.get_all_embedding_providers():
            self.cache=None
            return
        prov,token=await self.model()
        cfg=self.plugin.config
        forums={s.strip().removesuffix("吧") for s in cfg.get("tieba_learning_forums",[]) if isinstance(s,str)}
        rows=await asyncio.to_thread(material,self.root,forums)
        from .public_voice import file_for,owner
        if owner(cfg):
            for url,rec in load(file_for(self.plugin)).items():
                pattern=rec["sample"]
                content=json.dumps(pattern,ensure_ascii=False)
                rows[digest("technique"+url+content)]=("technique",url,content,pattern.get("situation","")+" "+pattern["technique"])
        vectors=await asyncio.to_thread(self.read,token,rows)
        self.activate(token,rows,vectors)
        pending=[k for k in rows if k not in vectors]
        for n in range(0,len(pending),10):
            keys=pending[n:n+10]
            texts=[(rows[k][2]+" "+rows[k][3]) if rows[k][0] in ("zhihu","tieba") else rows[k][3] for k in keys]
            values=await asyncio.wait_for(prov.get_embeddings(texts),40)
            if len(values)!=len(keys):
                raise ValueError("incomplete embedding")
            batch={k:vector(v) for k,v in zip(keys,values)}
            await asyncio.to_thread(self.write,[(k,token,v.tobytes()) for k,v in batch.items()])
            vectors.update(batch)
            await asyncio.sleep(.25)
        self.activate(token,rows,vectors)
        if pending:
            logger.info(f"跨平台原文索引新增 {len(pending)}，可查 {len(vectors)}")

    async def loop(self):
        await asyncio.sleep(1)
        while self.plugin.config.get("recall_enabled",True):
            try:
                await self.refresh()
            except Exception as e:
                logger.warning(f"跨平台原文索引待补齐 ({type(e).__name__})")
            await asyncio.sleep(180)

    async def rank(self,text):
        cache=self.cache
        if not cache or self.lock.locked():
            return None
        async with self.lock:
            provider,token=await self.model()
            if cache[0]!=token:
                return None
            q=vector(await provider.get_embedding(text))
        scores=np.einsum('ij,j->i',cache[2],q)
        choices=[]
        best={}
        style_hits=[]
        order=np.argsort(-scores)
        if self.plugin.config.get("enable_style_learning") and self.plugin.config.get("zhihu_auto_adopt_style"):
            style_hits=[(float(scores[i]),cache[1][i]) for i in order
                        if cache[1][i][0]=="technique" and scores[i]>=.5][:2]
        strongest=max((float(scores[i]) for i in order if cache[1][i][0]!="technique"),default=0.)
        for i in order:
            score=float(scores[i])
            item=cache[1][i]
            if item[0]=="technique":
                continue
            if score<max(.0,min(1.,float(self.plugin.config.get("recall_min_similarity",.55)))):
                break
            medium,url,title,body=item
            if score<strongest-.065:
                break
            if url in best or best.get(medium,0)>=3:
                continue
            choices.append((score,item))
            best[medium]=best.get(medium,0)+1
            best[url]=1
            if len(choices)>=7:
                break
        # Prefer the actual line over a long scene summary; score titles as supporting evidence.
        def relevance(row):
            score,(medium,url,title,body)=row
            q=norm(text)
            tokens={q[i:i+2] for i in range(len(q)-1)}
            overlap=sum(t in norm(title) for t in tokens)
            return score+.014*min(4,overlap)-(.022 if medium.endswith(("_dm","_scene")) else 0)
        return sorted(choices,key=relevance,reverse=True) + style_hits

    async def match(self,q,group):
        choices=await self.rank(q)
        if not choices or self.lock.locked():
            return None
        now=time.monotonic()
        choices=[h for h in choices if now-self.recent.get((group,h[1][1]),-1e6)>900]
        if not choices:
            return None
        # Two independent, uncommon anchors can establish a match even if the wording changed.
        query=norm(q)
        pool=self.cache[1]
        def anchors(h):
            score,(_,_,title,body)=h
            if score<.60:
                return 0
            found=norm(title+body)
            weight=0
            pos=0
            while pos<len(query)-1:
                pair=query[pos:pos+2]
                if pair in found and sum(pair in (t+b) for _,_,t,b in pool)<=max(3,len(pool)//75):
                    weight+=1
                    pos+=2
                else:
                    pos+=1
            return weight
        strong=max(choices,key=anchors)
        if strong[1][0]!="technique" and anchors(strong)>=2:
            return strong
        from .zhihu_learning import _generate
        cfg=self.plugin.config
        from .learning_config import choose
        pid=choose(cfg,"recall_gate_provider")
        items={str(i):[item[2],item[3]] for i,(_,item) in enumerate(choices,1)}
        async with self.lock:
            answer=await _generate(self.plugin.context,pid,cfg["style_recall_gate"],{"群聊":q,"引文":items})
        answer=answer.strip().strip("。.")
        if answer not in items:
            return None
        return choices[int(answer)-1]

    async def reference(self,text,group):
        q=clean(text)
        if not self.plugin.config.get("recall_enabled",True) or not self.cache or not 6<=len(norm(q))<=180 or _SUSPECT.search(text) or re.search(r"\d{6,}|验证码|手机号|家庭住址|身份证|私密|口令",text):
            return
        try:
            hit=await asyncio.wait_for(self.match(q,group),3.8)
        except Exception:
            return
        if not hit:
            return
        score,(medium,url,title,body)=hit
        now=time.monotonic()
        if now-self.recent.get((group,url),-1e6)<900:
            return
        self.recent={k:v for k,v in self.recent.items() if now-v<900}
        self.recent[(group,url)]=now
        if medium=="technique":
            return "已通过跨话题盲测的一种可选写法。只借关系，用眼前的人与事回一句。别复述原话，不合适就忽略。"+title
        return self.plugin.config["style_recall_prompt"]+"\n"+json.dumps(
            {"来源类别":medium,"出处":title,"片段":body,"链接":url},ensure_ascii=False)
