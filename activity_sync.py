"""Durable, persona-scoped delivery of verified public events only."""
import asyncio
import sqlite3
import time
from pathlib import Path
from contextlib import closing
from astrbot.api import logger
from .bili_course import dump, load
from .public_voice import owner, scope

def receipt(path, sid, persona, key):
    uri=Path(path).resolve().as_uri()+'?mode=ro'
    with closing(sqlite3.connect(uri,uri=True,timeout=2)) as db:
        matches=db.execute("""SELECT id,
            json_extract(metadata,'$.session_id'),
            json_extract(metadata,'$.persona_id'),
            json_extract(metadata,'$.public_scope')
            FROM documents WHERE json_valid(metadata)
            AND json_extract(metadata,'$.category')='verified_public_activity'
            AND json_extract(metadata,'$.activity_key')=?""",(key,)).fetchall()
    if not matches:return None
    for rid,session,person,public in matches:
        if (session,person,public)==(sid,persona,sid):return rid
    raise ValueError("activity scope mismatch")

class Sync:
    def __init__(self,exchange):
        self.ex=exchange
        self.wake=asyncio.Event()
        self.worker=None
        self._idle=None

    def start(self):
        if self.worker is None or self.worker.done():
            self.worker=asyncio.create_task(self.loop(),name='public-activity-sync')
        self.wake.set()

    async def stop(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker,return_exceptions=True)
            self.worker=None

    async def loop(self):
        while True:
            self.wake.clear()
            try:await self.flush()
            except Exception as exc:
                logger.warning('公开经历同步延后 %s',type(exc).__name__)
            try:await asyncio.wait_for(self.wake.wait(),30)
            except asyncio.TimeoutError:pass

    async def change(self,path,key,**kw):
        async with self.ex.lock:
            data=await asyncio.to_thread(load, path)
            if key not in data:return False
            data[key].update(kw)
            dump(path,data)
            return True

    def _pending(self, path, sid):
        try:
            st = path.stat()
        except FileNotFoundError:
            return None, {}
        stamp = (sid, path, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        if stamp == self._idle:
            return stamp, {}
        pending = {k: v for k, v in load(path).items() if v.get("sync") in ("pending", "sending")}
        return (None if pending else stamp), pending

    async def flush(self):
        from .shared import engine, tag
        ex=self.ex
        cfg=ex.p.config
        persona=owner(cfg)
        if not all(cfg.get(k,True) for k in ('enable_memory','share_activity','use_living_memory')) or not await ex.valid(persona):return
        sid=scope(cfg)
        path=ex.path()
        self._idle, pending = await asyncio.to_thread(self._pending, path, sid)
        if scope(cfg) != sid or ex.path() != path:
            return
        for key,row in pending.items():
            if row.get('sync') not in ('pending','sending') or row.get('due',0)>time.time():continue
            if row['kind'] not in ('ordinary','topic','followup') or row['at']<time.time()-30*86400:continue
            if key!=tag('publication'+row['tid']+'/'+row['pid']):continue
            lm=engine(ex.p)
            if not lm or not await ex.valid(persona) or scope(cfg)!=sid:return
            tries=row.get('tries',0)
            try:
                async def check():
                    return await asyncio.to_thread(receipt,lm.db_path,sid,persona,key)
                rid=await check()
                if not rid:
                    if tries>=5:
                        await self.change(path,key,sync='attention')
                        continue
                    if lm is not engine(ex.p) or not await ex.valid(persona):return
                    tries+=1
                    timeout=max(3,min(120,int(cfg.get('activity_sync_timeout',20))))
                    if not await self.change(path,key,sync='sending',tries=tries,due=time.time()+timeout+60):continue
                    try:
                        await asyncio.wait_for(lm.add_memory(
                            ex.describe(row),session_id=sid,persona_id=persona,importance=0.48,
                            metadata=dict(source='public_tieba',category='verified_public_activity',
                                          activity_key=key,public_scope=sid,public_at=row['at'])),timeout)
                    except Exception:
                        rid=await check()
                        if not rid:raise
                    else:rid=await check()
                if not rid:raise RuntimeError('no receipt')
                await self.change(path,key,sync='done',memory_id=str(rid),due=0,error='')
            except Exception as exc:
                await self.change(path,key,sync='pending',due=time.time()+min(1800,60*2**min(tries,5)),error=type(exc).__name__)
                logger.warning('公开经历同步等待核对 %s',type(exc).__name__)
