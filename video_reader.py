"""Read one verified page through the configured Bilibili client."""

import asyncio
from types import SimpleNamespace

import aiohttp

from .video_store import link


class Page:
    user_agent = "Mozilla/5.0"

    def __init__(self, reader, page):
        self.reader = reader
        self.page = page
        self.guard = self

    async def before_read(self):
        await asyncio.sleep(0.4)

    async def video_info(self, bv):
        info = await self.reader.info(bv)
        page = next(x for x in info["pages"] if x["page"] == self.page)
        self.aid = info["aid"]
        self.video = self.reader.video(bv)
        self.cid = int(page["cid"])
        return SimpleNamespace(
            bvid=bv,
            mid=int(info["owner"]["mid"]),
            cid=self.cid,
            title=info["title"]
            + (" · " + page["part"] if len(info["pages"]) > 1 else ""),
            duration=int(page["duration"]),
            link=link(bv, self.page),
        )

    async def _get_json(self, path, params, **kwargs):
        if path == "/x/player/wbi/v2":
            return {
                "data": {"subtitle": await self.video.get_subtitle(cid=self.cid) or {}}
            }
        if path == "/x/player/wbi/playurl":
            return {"data": await self.video.get_download_url(cid=self.cid, html5=True)}
        raise ValueError("unexpected route")

    async def _get_text(self, url, **kwargs):
        if url.startswith("https://comment.bilibili.com/"):
            return await self.video.get_danmaku_xml(cid=self.cid)
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20), cookie_jar=aiohttp.DummyCookieJar()
        ) as s:
            async with s.get(url, allow_redirects=False) as r:
                if r.status != 200:
                    raise ValueError("subtitle response")
                body = bytearray()
                async for part in r.content.iter_chunked(32768):
                    body.extend(part)
                    if len(body) > 3000000:
                        raise ValueError("subtitle length")
                return body.decode("utf8")

    async def comment_page(self, vid, page):
        return await self.reader.comment_page(self.aid, page)
