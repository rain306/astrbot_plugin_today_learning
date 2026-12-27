"""Dashboard summary and management endpoints."""

import asyncio
import re
from datetime import datetime, timedelta, timezone


class Dashboard:
    def __init__(self, plugin, name):
        self.p = plugin
        self.closed = False
        self.learning = name.endswith("_learning")
        if hasattr(plugin.context, "register_web_api"):
            from .studio_api import Console

            self.console = Console(self, name)
            plugin.context.register_web_api(
                "/" + name + "/studio", self.console.api, ["POST"], "插件工作台"
            )
            from .records import Records

            self.records = Records(plugin, self)
            plugin.context.register_web_api(
                "/" + name + "/records", self.records.api, ["POST"], "视频学习记录"
            )
            plugin.context.register_web_api(
                "/" + name + "/overview", self.overview, ["GET"], "任务概览与联动状态"
            )

    async def overview(self):
        if self.closed:
            return dict(status="error", message="插件已停用")
        now = datetime.now(timezone(timedelta(hours=8)))
        p = self.p
        c = p.config
        host = getattr(p.context, "host", p.context) if self.learning else p.context
        partners = []

        def slot(name):
            try:
                return host.get_registered_star(
                    name if name == "meme_manager" else "astrbot_plugin_" + name
                )
            except Exception:
                return None

        def add(name, label, enabled, probe, role, alt):
            m = slot(name)
            obj = getattr(m, "star_cls", None)
            alive = bool(obj and getattr(m, "activated", False))
            good = False
            if alive and enabled:
                try:
                    good = bool(probe(obj))
                except Exception:
                    pass
            status = (
                "未安装"
                if m is None
                else "未启用"
                if not alive
                else "联动关闭"
                if not enabled
                else "接口就绪"
                if good
                else "暂不可用"
            )
            partners.append(
                [
                    label,
                    status,
                    role if good else alt,
                    str(getattr(m, "version", "") or "")[:25],
                    good,
                ]
            )

        def gcp(o):
            return callable(getattr(o, "on_llm_request", None))

        rows = []
        metrics = []
        timeline = []
        steps = []
        from .integrations import standalone
        from .shared import engine

        add(
            "self_learning",
            "Self Learning",
            c.get("use_self_learning"),
            lambda o: not standalone(p.context),
            "接收通过盲评的表达",
            "使用本插件语料库",
        )
        add(
            "livingmemory",
            "LivingMemory",
            c.get("use_living_memory") and c.get("enable_memory"),
            lambda o: callable(getattr(engine(p), "search_memories", None)),
            "按人格检索公开经历",
            "保留本地记录",
        )
        add(
            "group_chat_plus",
            "Group Chat Plus",
            c.get("gcp_context", True),
            gcp,
            "补充当前群聊请求，不接管回复",
            "使用 AstrBot 标准请求",
        )
        add(
            "bili_whale",
            "养鱼刷 B 站",
            any(
                c.get(k)
                for k in (
                    "bili_merge_feeds",
                    "bili_min_plays",
                    "bili_comment_memes",
                    "bili_one_pick",
                    "bili_take_whale",
                )
            ),
            lambda o: (
                p.whale_link and p.whale_link.bound and p.whale_link.bound[0] is o
            ),
            "已连接选片器"
            + ("，接收候选" if c.get("bili_take_whale") else "，独立采集"),
            "独立按视频、作者和主题读取",
        )
        add(
            "multi_parser",
            "多平台解析",
            c.get("use_link_parser"),
            lambda o: bool(type(o).__module__),
            "辅助识别群内分享",
            "平台采样独立运行",
        )
        add(
            "memewiki",
            "梗百科",
            c.get("wiki_recall"),
            lambda o: isinstance(getattr(o, "_user_terms", None), dict),
            "只读查询本地词条",
            "使用本地语料检索",
        )
        add(
            "meme_manager",
            "表情包管理器",
            c.get("use_meme_manager"),
            lambda o: hasattr(o, "auto_collect_manager"),
            "评论图片交给管理器筛选",
            "跳过表情收录",
        )

        def aggregate():
            state = p.zhihu_archive._read(p.zhihu_archive.learning_path)
            from .public_voice import scope
            from .video_store import archives, read

            for _, folder, _ in archives(p.catalog.directory, scope(c)):
                state.update(read(folder / "supplement" / "jobs.json"))
            return [
                (
                    k,
                    sum(
                        1
                        for v in state.values()
                        if v.get("platform", "zhihu") == k
                        and v.get("learning_day") == now.date().isoformat()
                    ),
                    sum(
                        1
                        for v in state.values()
                        if v.get("platform", "zhihu") == k
                        and v.get("blind_passed") is True
                    ),
                )
                for k in ["tieba", "bili", "zhihu"]
            ]

        import time
        from .public_voice import scope as owner_scope
        stamp = (owner_scope(c), now.date())
        ttl = max(0, min(300, int(c.get("overview_seconds",30))))
        if not hasattr(self, "_rollup_lock"):
            self._rollup_lock = asyncio.Lock()
        async with self._rollup_lock:
            cache = getattr(self, "_rollup", None)
            if cache and cache[0] == stamp and time.monotonic()-cache[1] < ttl:
                counts = cache[2]
            else:
                counts = await asyncio.to_thread(aggregate)
                self._rollup = (stamp, time.monotonic(), counts)
        used = sum(v for k, v, b in counts)
        passed = sum(b for k, v, b in counts)
        from .bili_course import load
        from .public_voice import file_for

        current_voices = await asyncio.to_thread(load,file_for(p))
        metrics = [
            ["今日计入额度", used],
            ["历史盲评通过", passed],
            ["人格可用手法", len(current_voices)],
        ]
        from .voice_examples import examples
        from .public_voice import scope as voice_scope
        voices = [v for v in current_voices.values() if v.get("platform") == "bili"]
        signals = [v for v in p.weights.rows.values() if v.get("persona") == voice_scope(c)]
        diag = p.weights.stats.get(voice_scope(c), {})
        metrics.extend([
            ["本次加载 · 贴吧请求",diag.get("tieba_requests",0)],
            ["本次加载 · 贴吧提供例句",diag.get("tieba_offers",0)],
            ["视频接话示例", sum(len(examples(v)) for v in voices)],
            ["携带参考的群回复", sum(v.get("sent", 0) for v in signals)],
            ["视频手法反馈计分次数", sum(v.get("n", 0) for v in signals)],
            ["本次加载 · 群聊文本请求", diag.get("request",0)],
            ["本次加载 · 闲聊短句引导", diag.get("brief",0)],
            ["本次加载 · 戳一戳接话", diag.get("gesture_poke", 0)],
            ["本次加载 · 群聊附件接话", diag.get("gesture_media", 0)],
            ["本次加载 · 单独提及接话", diag.get("gesture_mention", 0)],
            ["本次加载 · 纯表情接话", diag.get("gesture_face", 0)],
            ["本次加载 · 称呼聚焦原话", diag.get("vocative_focus", 0)],
            ["本次加载 · 标注多人发言", diag.get("speaker_mark", 0)],
            ["本次加载 · 提示核对记忆归属", diag.get("memory_scope", 0)],
            ["本次加载 · 正常回应略过预设例句", diag.get("tone_skip_presets", 0)],
            ["本次加载 · 普通问候", diag.get("tone_greeting", 0)],
            ["本次加载 · 操作求助", diag.get("tone_help", 0)],
            ["本次加载 · 情绪与停止玩笑", diag.get("tone_care", 0)],
            ["跨话题对白 · 当前载入", len(getattr(p.recall,"_demos",([],))[0]) if c.get("qq_demo_enabled") and getattr(p.recall,"_demo_key",("",))[0]==voice_scope(c) else 0],
            ["本次加载 · 示例语境判断", diag.get("demo_checks",0)],
            ["本次加载 · 注入跨话题示例", diag.get("demo_used",0)],
            ["本次加载 · 示例匹配超时", diag.get("demo_timeout",0)],
            ["本次加载 · 示例匹配异常", diag.get("demo_errors",0)],
            ["本次加载 · 仅凭引用关联", diag.get("quote_only",0)],
            ["本次加载 · 已关联群回复", diag.get("sent",0)],
            ["本次加载 · 视频手法反馈计分", diag.get("assessed",0)],
            ["本次加载 · 视频手法提示", diag.get("offered",0)],
            ["本次加载 · 连续接话", diag.get("adjacent",0)],
            ["本次加载 · 保留自学习示例", diag.get("partner",0)],
            ["本次加载 · 视频反馈送评", diag.get("linked",0)],
        ])
        for k, title, key, detail in [
            (
                "tieba",
                "贴吧",
                "tieba_learning_enabled",
                str(len(c.get("tieba_learning_forums", [])))
                + " 个吧 · "
                + " / ".join(c.get("tieba_learning_times", [])),
            ),
            (
                "bili",
                "B 站",
                "bili_learning_enabled",
                str(len(c.get("bili_video_ids", [])))
                + " 条视频来源 · 每日解析 "
                + str(c["bili_video_limit"])
                + " 个视频或分 P · 片段学习",
            ),
            (
                "zhihu",
                "知乎",
                "zhihu_enabled",
                str(len(c.get("zhihu_topics", [])))
                + " 个主题 · 每 "
                + str(c.get("zhihu_interval_hours"))
                + " 小时",
            ),
        ]:
            u = next(v for name, v, b in counts if name == k)
            ready = (
                c.get(key)
                and (k != "tieba" or c.get("native_sampling"))
                and (
                    k != "bili"
                    or "style_adoption" in p.zhihu_archive._learning_channels()
                )
                and (k != "zhihu" or c.get("zhihu_credential"))
            )
            cap = p.zhihu_archive._daily_learning_limit(k)
            show = "不限" if k == "bili" and not cap else str(cap)
            rows.append(
                [
                    title,
                    detail,
                    f"今日 {u} / {show}"
                    if ready
                    else ("检查配置" if c.get(key) else "关闭") + " · 每日 " + show,
                    bool(ready),
                ]
            )
        rows.append(
            [
                "QQ 群",
                str(len(c.get("zhihu_learning_groups", [])))
                + " 个群 · "
                + str(c.get("feedback_mode", ""))
                + f" · 每群每日分析 {c['style_feedback_limit']} 次、盲评 {c['style_feedback_blind_limit']} 次",
                "监听中" if p.feedback.task and not p.feedback.task.done() else "暂停",
                bool(p.feedback.task and not p.feedback.task.done()),
            ]
        )
        summary = (
            "表达筛选与盲评" if c.get("enable_style_learning") else "表达学习已关闭"
        )
        steps = [
            [
                "样本筛选",
                "按来源评估表达是否适合当前人格",
                "已开启" if c.get("enable_style_learning") else "关闭",
                bool(c.get("enable_style_learning")),
            ],
            [
                "盲评与复核",
                f"每次抽 {c.get('blind_task_count')} 题 · 最少胜出 {c.get('style_blind_min_wins')} 题",
                "自动采纳"
                if c.get("zhihu_auto_adopt_style") and c.get("enable_style_learning")
                else "未自动采纳",
                bool(
                    c.get("zhihu_auto_adopt_style") and c.get("enable_style_learning")
                ),
            ],
            [
                "记忆检索",
                "同一人格下的公开经历",
                "开启" if c.get("enable_memory") else "关闭",
                bool(c.get("enable_memory")),
            ],
            [
                "视频清单",
                "在插件功能页「B 站选集」按标题选择",
                "已配置" if c.get("bili_video_ids") else "待添加",
                bool(c.get("bili_video_ids")),
            ],
        ]
        from .wide_screen import label

        screen_label = label(c)
        extra = "公开语料按人格共享，群内例句按会话隔离。"
        rows.append(
            [
                "图片理解",
                "独立于表情收录 · 每次最多 " + str(c.get("vision_count", 2)) + " 张",
                "启用" if c.get("vision_enabled") else "关闭",
                bool(c.get("vision_enabled")),
            ]
        )
        from .public_voice import scope
        from .video_store import estimate, read, roots

        delta = {}
        for root in roots(p.catalog.directory, scope(c)):
            info = read(root / "supplement.json")
            if info and info.get("owner") == scope(c):
                progress = list(info.get("progress", {}).values())
                states = [a.get("states", {}) for a in progress]
                meter = {}
                for key in info.get("ids", []):
                    if not re.fullmatch(r"BV[0-9a-zA-Z]{10}", key):
                        continue
                    for k, v in read(root / key / "supplement" / "usage.json").items():
                        row = meter.setdefault(k, {})
                        for col, value in v.items():
                            row[col] = row.get(col, 0) + value
                delta = dict(
                    usage=estimate(meter, c),
                    status=info.get("status"),
                    phase=info.get("phase"),
                    done=sum(bool(x.get("done")) for x in progress),
                    skipped=sum(x.get("duplicate_source", 0) for x in states),
                    merged=sum(x.get("duplicate_method", 0) for x in states),
                    total=len(info.get("ids", [])),
                    active=sum(x.get("processed", 0) for x in states),
                    issue=info.get("issue") if info.get("status") == "paused" else "",
                    video=info.get("video") or "",
                )
        from .spending import status as spending_status

        return dict(
            status="ok",
            data=dict(
                spend=await asyncio.to_thread(spending_status,p),
                screen_label=screen_label,
                delta=delta,
                steps=steps,
                metrics=metrics,
                coach=p.feedback.coach.overview(),
                voice_examples=[examples(v)[:2] for v in voices if examples(v)],
                partners=partners,
                rows=rows,
                timeline=timeline,
                summary=summary,
                extra=extra,
                time=now.strftime("%m-%d %H:%M:%S"),
            ),
        )
