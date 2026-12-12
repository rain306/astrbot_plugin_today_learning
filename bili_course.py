"""Online read-only Bilibili sources, scoped queues and evidence for blind review."""
import asyncio,hashlib,html,json,re,time
from datetime import datetime,timezone,timedelta
from urllib.parse import urlsplit,parse_qs
import aiohttp
from astrbot.api import logger
from .catalog import _atomic_text
from .access import fields
from .learning_config import choose,generate,instructions
from .zhihu_learning import _model_json,_quoted_text,_SUSPECT

BV=re.compile(r'BV[a-zA-Z0-9]{10}')
TZ=timezone(timedelta(hours=8))
def dump(path,value):
    _atomic_text(path,json.dumps(value,ensure_ascii=False))
def load(path):
    return json.loads(path.read_text('utf8')) if path.exists() else {}
def tag(obj):
    return hashlib.sha256(json.dumps(obj,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
def text(s,n=100):
    return _quoted_text(html.unescape(str(s or '')),n).strip()
def bound(v,n,lo=1):
    return max(lo,min(n,int(v)))
def parse(value):
    s=str(value).strip()
    if BV.fullmatch(s):return s,1
    u=urlsplit(s)
    m=re.fullmatch(r'/video/(BV[A-Za-z0-9]{10})/?',u.path)
    if m and u.scheme=='https' and u.netloc in ('www.bilibili.com','bilibili.com'):
        page=parse_qs(u.query).get('p',['1'])[0]
        if page.isdigit() and 0<int(page)<=10000:return m[1],int(page)
    return None
def compact(items):
    return list(dict.fromkeys(str(i).strip() for i in items if str(i).strip()))
def page_key(bv,n):return bv+'#'+str(n)
def select_range(items,cfg):
    rows=list(dict.fromkeys(items))
    if cfg['bili_range']=='指定数量':
        start=max(1,int(cfg.get('bili_start',1)))-1
        return rows[start:start+bound(cfg.get('bili_count',5),10000)]
    return rows

class Reader:
    """Only video IDs and candidate text leave the adapter."""
    def __init__(self,p):
        from bilibili_api import Credential
        self.credential=Credential(**fields(p.config,'bili',p.catalog.directory))
    def video(self,bv):
        from bilibili_api import video
        if not BV.fullmatch(bv):raise ValueError('BV')
        return video.Video(bvid=bv,credential=self.credential)
    async def info(self,bv):
        result=await self.video(bv).get_info()
        if result.get('bvid')!=bv:raise ValueError('unexpected BV')
        return result
    async def collection(self,bv,page,cfg):
        if cfg['bili_range']=='仅指定视频':return [(bv,page)]
        info=await self.info(bv)
        season=info.get('ugc_season') or {}
        self.titles={(bv,int(row['page'])):row.get('part') for row in info.get('pages',[]) if row.get('page')}
        ids=[]
        for sec in season.get('sections') or []:
            for item in sec.get('episodes',[]):
                vid=item.get('bvid') or (item.get('arc') or {}).get('bvid')
                if isinstance(vid,str) and BV.fullmatch(vid):
                    ids.append((vid,1))
                    self.titles[(vid,1)]=item.get('title') or (item.get('arc') or {}).get('title')
        sid=int(season.get('id') or info.get('season_id') or 0)
        total=int(season.get('ep_count') or 0)
        if sid and (not ids or total>len(set(ids))):
            from bilibili_api import user
            user_id=int(season.get('mid') or info['owner']['mid'])
            owner=user.User(user_id,credential=self.credential)
            pages=[]
            for pn in range(1,101):
                r=await owner.get_channel_videos_season(sid,pn=pn,ps=100)
                if int((r.get('meta') or {}).get('season_id') or sid)!=sid:raise ValueError('collection mismatch')
                self.titles.update({(a['bvid'],1):a.get('title') for a in r.get('archives',[]) if a.get('bvid')})
                batch=[(a['bvid'],1) for a in r.get('archives',[]) if BV.fullmatch(str(a.get('bvid','')))]
                if not batch or all(v in pages for v in batch):break
                pages.extend(batch)
                count=int((r.get('page') or {}).get('total') or total)
                if (count and len(set(pages))>=count) or (not count and len(batch)<100):break
                await asyncio.sleep(1.5)
            ids=pages or ids
            if not ids or total>len(set(ids)):raise ValueError('incomplete season')
        if not ids:
            ids=[(bv,int(row['page'])) for row in info.get('pages',[]) if row.get('page')] or [(bv,page)]
        return select_range(ids,cfg)
    async def listing(self,kind,value,limit):
        from bilibili_api import user,search
        if kind=='uid':
            resp=await user.User(int(value),credential=self.credential).get_videos(ps=limit)
            rows=resp.get('list',{}).get('vlist',[])
        else:
            resp=await search.search_by_type(value,search_type=search.SearchObjectType.VIDEO,page_size=limit)
            rows=resp.get('result',[])
        out={}
        for r in rows:
            bv=str(r.get('bvid',''))
            if not BV.fullmatch(bv) or (kind=='uid' and str(r.get('mid',value))!=value):continue
            out[bv]={'title':text(r.get('title')),'intro':text(r.get('description') or r.get('desc'),150)}
        return list(out.items())[:limit]
    async def subtitles(self,v,cid):
        sub=await v.get_subtitle(cid=cid)
        tracks=sorted((t for t in (sub or {}).get('subtitles',[]) if 'zh' in str(t.get('lan')) and t.get('subtitle_url')),key=lambda t:str(t.get('lan')).startswith('ai-'))
        if not tracks:return []
        url=tracks[0]['subtitle_url']
        if url.startswith('//'):url='https:'+url
        u=urlsplit(url)
        if u.scheme!='https' or u.hostname!=u.netloc or not u.netloc.endswith(('.hdslb.com','.bilibili.com','.biliapi.net','.bilivideo.com')):return []
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12),cookie_jar=aiohttp.DummyCookieJar()) as s:
            async with s.get(url,allow_redirects=False) as r:
                if r.status!=200:return []
                blob=bytearray()
                async for chunk in r.content.iter_chunked(32768):
                    blob.extend(chunk)
                    if len(blob)>3_000_000:raise ValueError('subtitle length')
        return [(int(float(x['from'])),'字幕',text(x.get('content'),110)) for x in json.loads(blob).get('body',[])[:5000]]
    async def reactions(self,v,cid):
        xml=await v.get_danmaku_xml(cid=cid)
        return [(int(float(m[1])),'弹幕',text(m[2],65)) for m in re.finditer(r'<d p="([0-9.]+),[^"]{1,320}">([^<]{1,280})</d>',xml[:1500000])][:500]
    async def comments(self,aid):
        from bilibili_api import comment
        result=await comment.get_comments(aid,comment.CommentResourceType.VIDEO,order=comment.OrderType.LIKE,credential=self.credential)
        self.pictures=[v['img_src'] for r in (result.get('replies') or [])[:10] for v in ((r.get('content') or {}).get('pictures') or []) if isinstance(v,dict) and v.get('img_src')][:8]
        return [(0,'热评',(text((r.get('content') or {}).get('message'),120))) for r in (result.get('replies') or [])[:10]]
    async def evidence(self,bv,page,uid=''):
        info=await self.info(bv)
        if uid and str(info['owner']['mid'])!=str(uid):raise ValueError('UID mismatch')
        part=next((p for p in info.get('pages',[]) if int(p['page'])==page),None)
        if not part:raise ValueError('P mismatch')
        self.cover=info.get('pic');self.pictures=[]
        cid=int(part['cid']);v=self.video(bv)
        by_time=[];comments=[];unavailable=[]
        for label,method,args,out in [('字幕',self.subtitles,(v,cid),by_time),('弹幕',self.reactions,(v,cid),by_time),('热评',self.comments,(int(info['aid']),),comments)]:
            try:
                batch=await asyncio.wait_for(method(*args),22)
                out.extend(x for x in batch if len(x[2])>=2 and not _SUSPECT.search(x[2]))
            except Exception as exc:
                unavailable.append(label)
                logger.info('视频材料 %s 不可用 (%s)',label,type(exc).__name__)
        by_time.sort(key=lambda x:x[0])
        if len(by_time)>180:
            step=(len(by_time)-15)/11
            by_time=[v for i in range(12) for v in by_time[round(i*step):round(i*step)+15]]
        rows=list(dict.fromkeys(by_time+comments))
        if len(rows)<2 and unavailable:raise ValueError('insufficient evidence')
        return text(info['title'])+' '+text(part.get('part')),cid,rows

class BiliCourse:
    def __init__(self,plugin):
        self.plugin=plugin;self.arc=plugin.zhihu_archive
        self.task=None;self.bound='';self.busy=False
    def bind(self):
        from .public_voice import scope
        sid=scope(self.plugin.config)
        if not sid:return False
        if self.bound!=sid:
            if self.busy:return False
            self.file=self.plugin.catalog.directory/'online-video'/(sid[8:]+'.json')
            self.state=load(self.file)
            self.bound=sid
        return True
    def start(self):
        if self.plugin.config.get('bili_learning_enabled') and not self.task:self.task=asyncio.create_task(self.loop())
    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
            self.task=None
    def add(self,bv,page,source,uid=''):
        if not BV.fullmatch(bv) or not 1<=page<=10000:return
        row=self.state.setdefault('queue',{}).setdefault(page_key(bv,page),dict(bv=bv,page=page,source=source,uid=uid))
        refs=row.setdefault('refs',[row['source']])
        if source not in refs:refs.append(source)
    def offer(self,ids):
        c=self.plugin.config
        if not (c.get('bili_take_whale') and c.get('bili_learning_enabled') and self.bind()):return
        for bv in ids[:8]:self.add(str(bv),1,'whale')
        dump(self.file,self.state)
    def sources(self):
        cfg=self.plugin.config
        for raw in compact(cfg.get('bili_video_ids',[])):
            parsed=parse(raw)
            if parsed:yield 'bv',parsed
        for uid in compact(cfg.get('bili_uids',[])):
            if re.fullmatch('[1-9][0-9]{0,18}',uid):yield 'uid',uid
        for topic in compact(cfg.get('bili_topics',[])):
            if len(topic)<=90:yield 'topic',topic
    async def discover(self,reader,now):
        cfg=self.plugin.config
        scans=self.state.setdefault('scans',{})
        ids={'whale'} if cfg.get('bili_take_whale') else set()
        due=[]
        for kind,val in self.sources():
            key=tag([kind,val,cfg['bili_range'],cfg.get('bili_start',1),cfg.get('bili_count',5)] if kind=='bv' else [kind,val,cfg.get('bili_author_mode')])
            ids.add(key)
            if scans.get(key,{}).get('next',0)<=now:due.append((kind,val,key))
        for kind,val,key in sorted(due,key=lambda v:scans.get(v[2],{}).get('next',0))[:3]:
            last=scans.setdefault(key,{})
            last['next']=now+bound(cfg.get('bili_scan_hours',12),168)*3600
            try:
                if kind=='bv':
                    for bv,n in await reader.collection(*val,cfg):self.add(bv,n,key)
                    if cfg['bili_range']!='追踪更新':last['next']=10**12
                else:
                    rows=await reader.listing(kind,val,bound(cfg['bili_candidates'],20))
                    seen=last.get('seen',[])
                    queue=self.state.get('queue',{})
                    pool=[r for r in rows if r[0] not in seen and not queue.get(page_key(r[0],1),{}).get("status")]
                    if pool:
                        count=bound(cfg['bili_per_source'],10)
                        indices=_model_json(await generate(self.plugin.context,choose(cfg,'bili_selector_provider'),instructions(self.plugin.context,cfg,'style_bili_select'),{'来源':kind,'主题':val if kind=='topic' else '指定作者','最多':count,'候选':{str(i):v for i,(_,v) in enumerate(pool,1)}}),500)
                        if not isinstance(indices,list) or not all(type(i)==int and 1<=i<=len(pool) for i in indices):raise ValueError('choice')
                        for n in list(dict.fromkeys(indices))[:count]:self.add(pool[n-1][0],1,key,val if kind=='uid' else '')
                    last['seen']=list(dict.fromkeys([b for b,_ in rows]+seen))[:1000]
                    if kind=='uid' and cfg['bili_author_mode']!='追踪更新' and rows:last['next']=10**12
                last.pop('error',None)
            except Exception as error:
                last['error']=type(error).__name__
                logger.warning('视频来源 %s 本轮未更新 (%s)',kind,type(error).__name__)
            dump(self.file,self.state)
        return ids
    async def tick(self):
        if self.busy:return
        await self.plugin._defaults()
        if not self.bind() or self.busy:return
        self.busy=True
        try:await self._tick()
        finally:self.busy=False
    async def _tick(self):
        c=self.plugin.config
        if not self.bind() or not c.get('bili_learning_enabled') or not self.arc._daily_learning_limit('bili') or not self.arc.public_targets() or 'style_adoption' not in self.arc._learning_channels():return
        day=datetime.now(TZ).date().isoformat()
        if self.state.get('day')!=day:self.state.update(day=day,used=0)
        if self.state['used']>=bound(c['bili_video_limit'],24,0):return
        now=time.time()
        if self.state.get('due',0)>now:return
        if self.arc._learning_capacity(self.arc._read(self.arc.learning_path),'bili')<=0:return
        reader=Reader(self.plugin)
        allowed=await self.discover(reader,now)
        if not self.bind():return
        for item in list(self.state.get('queue',{}).values()):
            if item.get('status') in ('done','filtered','held') or not allowed.intersection(item.get('refs',[item['source']])) or item.get('retry',0)>now:continue
            self.state['used']+=1
            self.state['due']=now+60*bound(c.get('bili_interval_minutes',20),1440,5)
            item['attempts']=item.get('attempts',0)+1
            item['retry']=now+21600
            dump(self.file,self.state)
            try:
                await self.analyse(reader,item)
                item.pop('error',None)
            except Exception as exc:
                item.update(error=type(exc).__name__,status='held' if item['attempts']>=3 else 'deferred')
                logger.warning('B 站深读未完成 (%s)',type(exc).__name__)
            dump(self.file,self.state)
            return
    async def analyse(self,reader,item):
        c=self.plugin.config
        title,cid,rows=await reader.evidence(item['bv'],item['page'],item.get('uid'))
        if not self.bind():return
        from .vision import observe
        visual=await observe(self.plugin,'bilibili',item['bv'],getattr(reader,'pictures',[]),[getattr(reader,'cover','')])
        if len(rows)<2:item['status']='filtered';return
        lines=[f'{n}秒 {k} {v}' if k!='热评' else '热评 '+v for n,k,v in rows]
        plan=_model_json(await generate(self.plugin.context,choose(c,'bili_planner_provider'),instructions(self.plugin.context,c,'style_bili_decide'),{'标题':title,'配图参考（非引文）':visual,'素材':dict(enumerate(lines,1))}),1600)
        if plan is None:item['status']='filtered';return
        ids=plan['lines']
        if not isinstance(ids,list) or not 1<=len(ids)<=15 or not all(type(i)==int and 1<=i<=len(rows) for i in ids):raise ValueError('lines')
        picked=sorted(set(i-1 for i in ids))
        evidence=[lines[i] for i in picked]
        sec=next((rows[i][0] for i in picked if rows[i][1]!='热评'),0)
        url=f"https://www.bilibili.com/video/{item['bv']}/?p={item['page']}&t={sec}"
        src=dict(topic=title[:60],title=title,lines=evidence,visual='以在线文本为准，热评和配图均不代表视频原话。'+visual,excerpt=' / '.join(evidence),insight=text(plan['insight'],200),targets=['expression'])
        item.update(status='done',cid=cid,url=url,fp=tag(evidence),sample=src)
    async def loop(self):
        await asyncio.sleep(10)
        while self.plugin.config.get('bili_learning_enabled'):
            try:await asyncio.wait_for(self.tick(),450)
            except Exception as exc:logger.warning('B 站采集本轮暂停 (%s)',type(exc).__name__)
            await asyncio.sleep(60)
    def enqueue(self):
        if not self.bind() or not self.arc._daily_learning_limit('bili'):return
        state=self.arc._read(self.arc.learning_path)
        known={j.get('fingerprint') for j in state.values()}
        for item in self.state.get('queue',{}).values():
            if self.arc._learning_capacity(state,'bili')<=0:break
            if item.get('status')!='done' or 'sample' not in item:continue
            url=item['url']
            if url not in state and item['fp'] not in known:
                state[url]=dict(platform='bili',online_v3=True,groups={g:{} for g in self.arc.public_targets()},source=item['sample'],fingerprint=item['fp'],targets=['expression'])
                self.arc._write(self.arc.learning_path,state)
                known.add(item['fp'])
            item.pop('sample',None)
            dump(self.file,self.state)
    def valid(self,url,job):
        return self.bind() and any(i.get('url')==url and i.get('fp')==job.get('fingerprint') and tag(job['source']['lines'])==i['fp'] for i in self.state.get('queue',{}).values())
    async def snapshot(self,url,job,groups):
        return 'bili-v3-'+tag([url,job['sample']])[:24]
