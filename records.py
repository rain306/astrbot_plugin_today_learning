"""Authenticated video history, filtered to the current public persona."""

import asyncio
from datetime import datetime

from .bili_course import TZ, dump
from .public_voice import file_for, scope
from .video_store import (
    archives,
    budget_state,
    digest,
    estimate,
    ident,
    link,
    owner_dir,
    price,
    read,
)


class Records:
    def __init__(self, p, view):
        self.p = p
        self.view = view

    def report(self, sid, op, key, queue):
        p = self.p
        root = p.catalog.directory
        live = read(p.zhihu_archive.learning_path)
        voices = read(file_for(p))
        rows = []
        seen = set()
        index = read(owner_dir(root, sid) / "index.json")
        for k, f, e in archives(root, sid):
            if k in seen or key and key != k:
                continue
            seen.add(k)
            legacy = f.parent.name.startswith("season-")
            progress = (
                read(f.parent / "resume.json").get("progress", {}).get(k, {})
                if legacy
                else {}
            )
            if op == "markdown":
                path = f / "原片语料.md"
                if path.is_symlink():
                    raise ValueError
                text = path.read_text("utf8")
                if digest(text) != read(f / "manifest.json").get("markdown_sha256"):
                    raise ValueError
                return dict(markdown=text)
            title = e.get("title") or read(f / "timeline.json").get("title", k)
            extra = read(f / "supplement" / "candidates.json") or []
            clips = read(f / "candidates.json") + extra
            additional = read(f / "supplement" / "jobs.json")
            details = []
            skipped = wide_count = 0
            for x in clips:
                url = x.get("job_key") or x["url"]
                j = additional.get(url) or live.get(url, {})
                if j.get("video_owner", sid) != sid:
                    url = x["url"] + "&scope=" + sid[8:20]
                    j = additional.get(url) or live.get(url, {})
                if j.get("fingerprint") != x["fingerprint"] or (
                    j.get("video_owner") != sid and not legacy
                ):
                    j = {}
                wide_count += int(bool(j.get("wide_meta")))
                skipped += int((j.get("blind_counts") or {}).get("skipped", 0))
                stored = voices.get(url, {}).get("sample", {})
                groups = j.get("groups", {}).values()
                mem = any(
                    g.get("memory_id") not in (None, "", "skipped") for g in groups
                )
                status = j.get("status") or ("held" if j.get("held") else "pending")
                it = dict(
                    dedup=j.get("dedup", {}),
                    status=status,
                    passed=j.get("blind_passed") is True,
                    active=bool(stored),
                    memory=mem,
                )
                if op == "detail":
                    checked = j.get("screening") or j.get("wide_pending") or {}
                    it.update(
                        wide=j.get("wide_meta"),
                        screen_reason=checked.get("reason", ""),
                        screen_axis=checked.get("axis", ""),
                        supplement=url in additional,
                        topic=x["topic"],
                        kind=x.get("kind", "dialogue"),
                        at=x.get("start_ms"),
                        source=[v["hard"] or v["text"] for v in x["dialogue"]]
                        + x.get("reaction", []),
                        reason=(j.get("blind_counts") or {}).get("stop_reason")
                        or j.get("error")
                        or j.get("filter_reason")
                        or j.get("transfer_check", {}).get("reason")
                        or j.get("screening", {}).get("reason", ""),
                        sample=stored or j.get("sample", {}),
                        exam=j.get("blind_counts", {}),
                        control=j.get("control_review", {}),
                        derived=j.get("derivation", {}).get("original_blind", {}),
                        example_live=bool(stored.get("expression")),
                    )
                details.append(it)
            url = link(e.get("bv", k), e.get("page", 1))
            vectors = (
                getattr(p.recall, "video_counts", {}).get(url)
                if getattr(p.recall, "ready_scope", "") == sid
                else None
            )
            row = dict(
                key=k,
                title=title,
                stage="ready",
                total=len(details),
                supplement=len(extra),
                duplicate_source=sum(
                    x["status"] == "duplicate_source" for x in details
                ),
                duplicate_method=sum(
                    x["status"] == "duplicate_method" for x in details
                ),
                supplemented=sum(
                    bool(x["dedup"].get("adopt", {}).get("supplemented"))
                    for x in details
                ),
                completed=sum(x["status"] not in ("pending", "held") for x in details),
                held=sum(x["status"] == "held" for x in details),
                passed=sum(x["passed"] for x in details),
                active=sum(x["active"] for x in details),
                memories=sum(x["memory"] for x in details),
                vectors=vectors if vectors is not None else progress.get("vectors"),
                verified=e.get("verified") or progress.get("verified", False),
                released=bool(e.get("released_bytes")),
                usage=price(f, p.config),
                skipped=skipped,
                wide_count=wide_count,
                supplement_usage=estimate(
                    read(f / "supplement" / "usage.json"), p.config
                ),
                archived=e.get("done"),
                start=e.get("start"),
                frames=e.get("frames"),
                danmaku=e.get("danmaku"),
                comments=e.get("comments"),
                pages=e.get("comment_pages"),
                stop=e.get("comment_stop"),
            )
            if op == "detail":
                return dict(row=row, details=details)
            rows.append(row)
        if key:
            raise ValueError
        for x in queue:
            k = ident(x["bv"], x["page"])
            if k in seen:
                continue
            e = index.get(k, {})
            rows.append(
                dict(
                    key=k,
                    title=e.get("title", k),
                    stage=x.get("status", "waiting"),
                    step=e.get("stage"),
                    error=x.get("error"),
                    retry=x.get("retry"),
                    missing=e.get("missing", []),
                    start=e.get("start"),
                    usage=price(owner_dir(root, sid) / k, p.config),
                )
            )
        day = datetime.now(TZ).date().isoformat()
        return dict(
            rows=rows,
            used=sum(
                j.get("learning_day") == day and j.get("platform") == "bili"
                for j in live.values()
            ),
        )

    async def execute(self, data):
        p = self.p
        course = p.course
        op = data.get("op", "list")
        key = data.get("key", "")
        if self.view.closed or not course.bind():
            raise ValueError
        sid = course.bound
        if op in ("list", "detail", "markdown"):
            if bool(key) != (op != "list") or not isinstance(key, str):
                raise ValueError
            result = await asyncio.to_thread(
                self.report,
                sid,
                op,
                key,
                [dict(x) for x in course.state.get("queue", {}).values()],
            )
            if sid != scope(p.config) or self.view.closed:
                raise ValueError
            if op == "list":
                state = course.state
                result.update(
                    enabled=bool(p.config.get("bili_learning_enabled")),
                    reason=course.reason() or course.problem,
                    active=course.unfinished(),
                    budget=budget_state(owner_dir(p.catalog.directory, sid), p.config),
                    paused=course.paused(),
                    busy=course.busy,
                    due=state.get("due"),
                    videos=state.get("used", 0)
                    if state.get("day") == datetime.now(TZ).date().isoformat()
                    else 0,
                    video_limit=p.config["bili_video_limit"],
                    limit=p.config["bili_learning_daily_limit"],
                )
            return result
        if not p.config.get("bili_learning_enabled"):
            return dict(note="请先在配置页开启 B 站学习并保存。")
        if op == "pause":
            course.state["paused"] = True
            dump(course.file, course.state)
            return dict(note="已暂停排队，正在处理的单项会先完成。")
        if op == "continue":
            course.state["paused"] = False
        if op not in ("continue", "scan", "retry"):
            raise ValueError
        if course.reason():
            return dict(note=course.reason())
        if op == "retry":
            if course.busy or course.arc.reviewing:
                return dict(note="当前任务处理中，请在本轮完成后重试。")
            jobs = course.arc._read(course.arc.learning_path)
            changed = False
            for job in jobs.values():
                if (
                    job.get("video_owner") == sid
                    and job.get("video_key") == key
                    and job.get("held")
                    and "source" in job
                ):
                    job.update(attempts=0, held=False, retry_at=0)
                    changed = True
            if changed:
                course.arc._write(course.arc.learning_path, jobs)
            for item in course.state.get("queue", {}).values():
                if (
                    ident(item["bv"], item["page"]) == key
                    and item.get("status") == "held"
                ):
                    item.update(attempts=0, status="waiting", retry=0)
                    changed = True
            if not changed:
                return dict(note="没有需要重试的失败任务。")
        dump(course.file, course.state)
        course.wake.set()
        course.arc.signal.set()
        return dict(note="已通知队列检查进度，仍遵循每日额度和最小间隔。")

    async def api(self):
        from astrbot.api.web import request

        try:
            data = await request.json(default={})
            if not isinstance(data, dict):
                raise ValueError
            return dict(status="ok", data=await self.execute(data))
        except Exception:
            return dict(
                status="error", message="记录不可用，请检查当前人格和归档状态后刷新。"
            )
