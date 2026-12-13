"""Resolve one public collection and apply an explicit selection atomically."""

import asyncio
import secrets
import time

from .bili_course import Reader, parse


def url(pair):
    bv, page = pair
    return bv if page == 1 else f"https://www.bilibili.com/video/{bv}?p={page}"


class Picker:
    def __init__(self, owner):
        self.owner = owner
        self.views = {}
        self.lock = asyncio.Lock()
        self.closed = False

    def revision(self):
        c = self.owner.config
        return (tuple(c.get("bili_video_ids") or []), c.get("bili_range"))

    async def execute(self, req):
        if self.closed:
            raise ValueError("插件已重载，请刷新页面。")
        if self.lock.locked():
            raise ValueError("正在处理选集，请稍后再试。")
        async with self.lock:
            rev = self.revision()
            if req.get("op") == "list":
                key = parse(req.get("link", ""))
                if not key:
                    raise ValueError("请填写 BV 号或完整的 B 站视频链接。")
                r = Reader(self.owner)
                info = await r.info(key[0])

                async def cached(_):
                    return info

                r.info = cached
                pairs = await r.collection(*key, {"bili_range": "全部"})
                titles = getattr(r, "titles", {})
                rows = []
                selected = {parse(v) for v in rev[0]}
                for i, pair in enumerate(pairs, 1):
                    title = (
                        titles.get(pair)
                        or (info.get("title") if pair[0] == key[0] else None)
                        or pair[0]
                    )
                    rows.append(
                        dict(
                            i=i,
                            title=str(title)[:180],
                            url=url(pair),
                            selected=pair in selected,
                        )
                    )
                token = secrets.token_hex(16)
                if len(self.views) >= 12:
                    self.views.pop(next(iter(self.views)))
                self.views[token] = (time.monotonic() + 900, rev, pairs)
                return dict(rows=rows, token=token, count=len(rev[0]), mode=rev[1])
            if req.get("op") != "save":
                raise ValueError("操作不支持。")
            token = str(req.get("token", ""))
            state = self.views.get(token)
            if not state or state[0] < time.monotonic() or state[1] != rev:
                raise ValueError("清单已过期或配置已变化，请重新解析。")
            if self.owner.course.busy:
                raise ValueError("正在学习视频，请稍后保存。")
            pairs = state[2]
            selection = req.get("selection")
            if (
                not isinstance(selection, list)
                or len(selection) > len(pairs)
                or not all(type(i) is int and 1 <= i <= len(pairs) for i in selection)
            ):
                raise ValueError("选集编号无效。")
            if rev[1] != "仅指定视频" and req.get("change_mode") is not True:
                raise ValueError("请确认将全部视频来源切换至仅指定视频。")
            chosen = set(selection)
            pool = set(pairs)
            keep = [v for v in rev[0] if parse(v) not in pool]
            keep.extend(url(v) for i, v in enumerate(pairs, 1) if i in chosen)
            values = dict(
                bili_video_ids=list(dict.fromkeys(keep)), bili_range="仅指定视频"
            )
            c = self.owner.raw_config
            old = c.get("video", {})
            new = {**old, **values}
            try:
                c.save_config({"video": new})
            except Exception:
                c["video"] = old
                raise
            self.owner.config.update(values)
            self.views.clear()
            return dict(count=len(values["bili_video_ids"]), saved=len(chosen))

    async def api(self):
        from astrbot.api.web import request

        try:
            data = await request.json(default={})
            if not isinstance(data, dict):
                return dict(status="error", message="请选择视频。")
            result = await asyncio.wait_for(self.execute(data), 85)
            return dict(status="ok", data=result)
        except ValueError as e:
            msg = str(e)
            return dict(
                status="error",
                message=msg
                if msg.startswith(("请", "正在", "清单", "选集", "插件已"))
                and len(msg) < 65
                else "解析未完成，请核对视频可见性及登录配置。",
            )
        except Exception:
            return dict(
                status="error", message="操作未完成，请检查网络、配置和登录状态。"
            )
