"""Read-only browse integration for the existing meme manager."""

import asyncio
import re
import tempfile
import time
from importlib import import_module
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from astrbot.api.message_components import Image


def adapter(context):
    slot = context.get_registered_star("meme_manager")
    plugin = getattr(slot, "star_cls", None)
    if (
        plugin is None
        or not getattr(slot, "activated", False)
        or not hasattr(plugin, "auto_collect_manager")
    ):
        return None
    return BrowseMemeBridge(plugin)


TIEBA_HOSTS = {
    "tiebapic.baidu.com",
    "imgsa.baidu.com",
    "imgsrc.baidu.com",
    "tbimg.baidu.com",
    "gss0.baidu.com",
}
BILI_HOSTS = {"i0.hdslb.com", "i1.hdslb.com", "i2.hdslb.com"}
MEME_WORDS = re.compile(
    r"\u8868\u60c5\u5305|\u6597\u56fe|\u53cd\u5e94\u56fe|\u52a8\u56fe|\u5b58\u56fe|\u5077\u56fe|reaction image|sticker|meme",
    re.I,
)
MAX_BYTES = 5 * 1024 * 1024
MAX_REQUEST = 8192


def eligible_image(source, value):
    image = value if isinstance(value, dict) else {"url": value}
    raw = image.get("url") or image.get("src")
    if not isinstance(raw, str) or len(raw) > 800:
        return None
    try:
        raw = "https:" + raw if raw.startswith("//") else raw
        url = urlsplit(raw)
        if url.scheme not in {"http", "https"} or url.netloc != url.hostname:
            return None
    except ValueError:
        return None
    path = url.path.split("@", 1)[0]
    if source == "zhihu":
        if not re.fullmatch(
            r"(?:pic[x1-9]?|pica|picx\d+)\.zhimg\.com", url.hostname or ""
        ):
            return None
        return urlunsplit(("https", url.hostname, path, "", ""))
    hosts = TIEBA_HOSTS if source == "tieba" else BILI_HOSTS
    if url.hostname not in hosts or not re.search(
        r"\.(jpe?g|png|gif|webp)$", path, re.I
    ):
        return None
    if source == "bilibili" and not path.startswith(
        ("/bfs/new_dyn/", "/bfs/album/", "/bfs/comment/")
    ):
        return None
    if source == "tieba" and not re.search(r"/(?:forum|pic|sign)/", path):
        return None
    # Tieba may return its own placeholder with HTTP 200 if this signed query is removed.
    query = url.query if source == "tieba" else ""
    return urlunsplit(("https", url.netloc, path, query, ""))


class BrowseMemeBridge:
    def __init__(self, plugin):
        self.plugin = plugin
        self.pkg = type(plugin).__module__.rsplit(".", 1)[0]
        self.root = Path(import_module(self.pkg + ".config").PLUGIN_DATA_DIR)
        self.temp = Path(
            import_module(self.pkg + ".backend.auto_collect").AUTO_COLLECT_TEMP_DIR
        )
        self.socket = self.root / "browse-meme.sock"
        self.server = None
        self.lock = asyncio.Lock()
        self.next_intake = {}
        self.seen_urls = {}
        self.tasks = set()

    async def collect(self, payload):
        source = payload.get("source")
        source_id = payload.get("source_id")
        images = payload.get("images")
        if (
            source not in ("tieba", "bilibili", "zhihu")
            or not isinstance(source_id, str)
            or not re.fullmatch(r"[A-Za-z0-9:_-]{1,128}", source_id)
            or not isinstance(images, list)
        ):
            return {"status": "invalid_input"}
        priority_by_url = {}
        for value in images[:8]:
            url = eligible_image(source, value)
            if url is None:
                continue
            image_text = ""
            if isinstance(value, dict):
                image_text = " ".join(
                    str(value.get(key) or "")[:120]
                    for key in ("alt", "title", "caption")
                )
            key = url.split("?", 1)[0]
            priority = (
                bool(MEME_WORDS.search(image_text)),
                key.lower().endswith(".gif"),
            )
            if key not in priority_by_url or priority > priority_by_url[key][0]:
                priority_by_url[key] = (priority, url)
        candidates = sorted(
            priority_by_url.values(), key=lambda value: value[0], reverse=True
        )[:2]
        candidates = [url for _, url in candidates]
        if payload.get("dry_run") is True:
            return {"status": "dry_run", "eligible": len(candidates)}
        if not candidates:
            return {"status": "no_candidate"}
        manager = self.plugin.auto_collect_manager
        if not (manager.enabled and manager._ready):
            return {"status": "disabled"}
        if self.lock.locked():
            return {"status": "busy"}
        async with self.lock:
            if not manager._daily_call_available() or manager.queue.qsize() >= 5:
                return {"status": "limited"}
            now = time.monotonic()
            candidates = [
                url
                for url in candidates
                if now >= self.seen_urls.get(url.split("?", 1)[0], 0)
            ]
            if not candidates:
                return {"status": "duplicate_url"}
            if now < self.next_intake.get(source, 0):
                return {"status": "cooldown"}
            pack_id, categories = await manager.prepare_manual(None)
            self.seen_urls = {
                url: expires for url, expires in self.seen_urls.items() if expires > now
            }
            for url in candidates:
                try:
                    content = await self.download(source, url)
                except (
                    aiohttp.ClientError,
                    TimeoutError,
                    asyncio.TimeoutError,
                    ValueError,
                ):
                    continue
                self.temp.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=self.temp, delete=False) as store:
                    store.write(content)
                    store.flush()
                try:
                    accepted = await manager._snapshot_and_enqueue(
                        Image.fromFileSystem(store.name),
                        pack_id,
                        categories,
                        source,
                        source_id,
                        marked=False,
                        message_key=source + ":" + source_id,
                    )
                finally:
                    await asyncio.to_thread(Path(store.name).unlink, missing_ok=True)
                self.seen_urls[url.split("?", 1)[0]] = now + 3600
                if accepted:
                    self.next_intake[source] = now + 900
                    return {"status": "queued"}
        return {"status": "skipped"}

    async def download(self, source, url):
        referer = (
            "https://tieba.baidu.com/"
            if source == "tieba"
            else "https://www.zhihu.com/"
            if source == "zhihu"
            else "https://www.bilibili.com/"
        )
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(
            timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()
        ) as session:
            async with session.get(
                url, allow_redirects=False, headers={"Referer": referer}
            ) as response:
                if response.status != 200 or not response.content_type.startswith(
                    "image/"
                ):
                    raise ValueError("Invalid image response")
                if (
                    response.content_length is not None
                    and response.content_length > MAX_BYTES
                ):
                    raise ValueError("Image too large")
                content = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    content.extend(chunk)
                    if len(content) > MAX_BYTES:
                        raise ValueError("Image too large")
                return bytes(content)
