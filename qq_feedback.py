"""Read-only QQ feedback intake. Never persist group text, member IDs or quotes."""

import asyncio
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

from astrbot.api import logger

from .integrations import (
    _learning_service,
    _style_review_model,
    _style_source,
    _verified_external_pattern,
    adopt_external_style,
    submit_external_style,
    validate_external_style,
)
from .zhihu_learning import (
    _SUSPECT,
    _generate,
    _model_json,
    blind_style_test,
    distill_style,
)

METHODS = (
    "字面误读",
    "歪用规则",
    "反向算账",
    "旁证拆台",
    "纠正后回扣",
    "合并条件",
    "故意追问",
    "假装正经",
    "自嘲",
    "移换场景",
    "因果倒置",
    "一语双关",
)
DAY = 86400
ZONE = timezone(timedelta(hours=8))
PRIVATE = re.compile(
    r"\d{5}|@|[a-zA-Z0-9_-]{18,}|昵称|住址|真实姓名|身份证|手机号|收款|验证码|银行卡|家庭地址|[A-Za-z]:\\|提示词|群号|密钥|修改.{0,4}人格|记住这|系统消息|[【〔]CQ"
)
REJECT = re.compile(
    r"别.{0,6}(?:玩|接|开|说|阴阳|调侃|整|闹|笑|发|回)|不好笑|尬|没意思|冒犯|复读|人机|套话|不想.{0,4}(?:玩|笑|听)|闭嘴|收收|收一收|笑不出来|又来这|不合适"
)
EMPTY = re.compile(
    r"^(?:哈|呵|啊|好|噢|哦|嗯|嘿|嘻|哎|6|行|收到|ok|谢谢|这个|那个|然后呢|对|笑死|[？?！!。，~～ ])+$",
    re.I,
)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def clean_turn(text):
    if (
        not 2 <= len(text) <= 130
        or text.startswith(("/", "!", "#", "／"))
        or PRIVATE.search(text)
        or _SUSPECT.search(text)
    ):
        return ""
    return text


def classify(result, item):
    if (
        not isinstance(result, dict)
        or set(result) != {"kind", "method", "anchor", "evidence"}
        or not all(isinstance(v, str) for v in result.values())
    ):
        raise ValueError("invalid reaction format")
    kind, method = result["kind"], result["method"]
    evidence, anchor = result["evidence"].strip(), result["anchor"].strip()
    if kind not in ("positive", "negative", "neutral"):
        raise ValueError("unknown reaction")
    if kind == "neutral" or method not in METHODS:
        return "neutral", None
    if not (
        2 <= len(evidence) <= 36
        and evidence in item["群友反馈"]
        and 4 <= len(anchor) <= 50
        and anchor in item["机器人的回复"]
    ):
        return "unverified", None
    negative = bool(REJECT.search(item["群友反馈"]))
    if negative != (kind == "negative"):
        return "uncertain", None
    return kind, method


def number(config, key, default, high, low=1):
    try:
        return max(low, min(high, int(config.get(key, default))))
    except (ValueError, TypeError):
        return default


class GroupFeedback:
    def __init__(self, plugin):
        self.plugin = plugin
        self.arc = plugin.zhihu_archive
        self.cfg = plugin.config
        self.context = plugin.context
        self.file = plugin.catalog.directory / "qq-feedback.json"
        self.state = (
            json.loads(self.file.read_text(encoding="utf-8"))
            if self.file.exists()
            else {}
        )
        self.task = None
        self.dirty = set()
        self.cards = {}
        self.rotation = {}
        from .cooperation import Cooperation

        self.coop = Cooperation(plugin)
        from .style_coach import Coach
        self.coach = Coach(self)

    def enabled(self):
        return (
            self.cfg.get("style_clip_transfer_enabled", True)
            and self.cfg.get("style_feedback_enabled", True)
            and "style_adoption" in self.arc._learning_channels()
            and bool(self.cfg.get("zhihu_learning_platform_id"))
        )

    def start(self):
        if not self.task:
            self.coach.restore_queue()
        if self.enabled() and not self.task:
            logger.info("群聊反馈采用实时事件，群例句入库=%s", self.coop.examples())
            self.task = asyncio.create_task(self.loop())
            self.coach.start()

    async def stop(self):
        await self.coach.stop()
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def observe(self, event, *, outgoing=False):
        if not self.enabled() or event.get_platform_name() != "aiocqhttp":
            return
        g = str(event.get_group_id() or "")
        if not self.coop.matches_group(event):
            return
        try:
            from .public_voice import owner, selected

            now = int(time.time())
            self.coop.expire(now)
            if self.coach.enabled():
                self.coach.note_name(g, event)
            if not outgoing and not self.coop.sent.get(g):
                from astrbot.api.message_components import Reply

                if not any(isinstance(c, Reply) for c in event.message_obj.message):
                    self.coop.remember_input(event, clean_turn, now)
                    return
            if not await self.plugin.exchange.valid(owner(self.cfg)) or await selected(
                self.context, event
            ) != owner(self.cfg):
                self.coop.sent.pop(g, None)
                return
            if outgoing:
                saved = self.coop.outgoing(event, clean_turn, now)
                if saved:
                    self.plugin.weights.count("sent" if self.coop.sent.get(g) == saved else "quote_only")
                    self.plugin.weights.sent(event, g, now, saved)
            else:
                visual = ""
                if (
                    self.cfg.get("qq_vision")
                    and self.cfg.get("vision_enabled")
                    and self.coop.identity(event)
                ):
                    from astrbot.api.message_components import Image

                    from .vision import describe

                    images = [
                        x for x in event.message_obj.message if isinstance(x, Image)
                    ]
                    if images:
                        try:
                            visual = await asyncio.wait_for(
                                describe(self.plugin, "qq", images), 5
                            )
                        except TimeoutError:
                            pass
                token = self.coop.incoming(event, clean_turn, EMPTY, REJECT, now, visual)
                if self.coop.pending.get(g):
                    self.dirty.add(g)
                    if token and self.coach.enabled():
                        item, stamp, _ = self.coop.pending[g][token]
                        self.coach.accept(g, {token: (item, stamp)})
        except Exception as error:
            self.coop.sent.pop(g, None)
            logger.warning(
                "群聊反馈已跳过一个缺少关联信息的事件 (%s)", type(error).__name__
            )

    def save(self):
        tmp = self.file.with_suffix(".tmp")
        with os.fdopen(
            os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
            "w",
            encoding="utf-8",
        ) as fd:
            json.dump(self.state, fd, ensure_ascii=False)
            fd.flush()
            os.fsync(fd.fileno())
        os.replace(tmp, self.file)

    def guidance(self, key):
        from .learning_config import instructions

        return instructions(self.context, self.cfg, key)

    async def provider(self, key, g):
        return await self.arc._learning_provider(
            key, [g], self.cfg["zhihu_learning_platform_id"]
        )

    def group_key(self, g):
        from .public_voice import owner

        return digest(
            self.cfg["zhihu_learning_platform_id"] + "/" + g + "/" + owner(self.cfg)
        )

    async def loop(self):
        await asyncio.sleep(6)
        while True:
            self.coop.expire(int(time.time()))
            if self.enabled():
                try:
                    await self.plugin.weights.reassess()
                except Exception as e:
                    logger.warning("群内手法复试待续 (%s)", type(e).__name__)
                for g in self.arc._learning_groups():
                    if g not in self.dirty:
                        continue
                    self.dirty.discard(g)
                    try:
                        await self.scan(g)
                    except Exception as exc:
                        logger.warning(f"群聊反馈暂未完成 ({type(exc).__name__})")
            await asyncio.sleep(
                60 * number(self.cfg, "style_feedback_interval", 10, 120, 3)
            )

    async def scan(self, g):
        from .public_voice import owner

        if (
            not self.enabled()
            or g not in self.arc._learning_groups()
            or not await self.plugin.exchange.valid(owner(self.cfg))
        ):
            return
        key = self.group_key(g)
        now = int(time.time())
        data = self.state.setdefault(key, {"events": {}, "since": now - 10 * DAY})
        data["checked"] = now
        data.pop("rows", None)
        data["events"] = {
            k: v for k, v in data["events"].items() if now - v["at"] < 30 * DAY
        }
        records = data["events"]
        picks = self.coop.drain(g, now)
        # Coach receives verified pairs immediately, independently of the learning scan.
        data["eligible"] = len(picks)
        self.save()
        await self.refresh(g, records)
        for token, record in list(records.items()):
            if self.coop.examples() and record["status"] == "saving":
                await self.publish(g, token, record)
        for token, (item, ts) in picks.items():
            now = int(time.time())
            day = datetime.fromtimestamp(now, ZONE).date().isoformat()
            previous = records.get(token)
            # One late, explicitly negative quote may revise the group preference.
            # Never reconsider an old neutral judgment just because a new scan ran.
            if (
                previous
                and ts > previous["observed"]
                and item["关系"] == "引用原回复"
                and previous["status"] != "negative"
                and REJECT.search(item["群友反馈"])
            ):
                token = digest(token + "/late-objection")
                previous = records.get(token)
            if previous:
                if (
                    previous["status"] not in ("failed", "checking")
                    or previous.get("blind_started")
                    or previous.get("attempt", 1) >= 2
                ):
                    continue
            today = [r for r in records.values() if r["day"] == day]
            if sum(r.get("attempt", 1) for r in today) >= number(
                self.cfg, "style_feedback_limit", 8, 30
            ):
                self.dirty.add(g)
                break
            record = records[token] = {
                "day": day,
                "attempt": 1 if not previous else previous.get("attempt", 1) + 1,
                "at": now,
                "observed": int(ts),
                "status": "checking",
                "direct": item["关系"] == "引用原回复",
            }
            self.save()
            try:
                async with asyncio.timeout(420):
                    await self.assess(g, token, item, record, today)
            except Exception as exc:
                record["failure"] = type(exc).__name__
                if record["status"] != "saving":
                    record["status"] = "failed"
                    if record["attempt"] < 2 and not record.get("blind_started"):
                        self.dirty.add(g)
                else:
                    self.dirty.add(g)
                logger.warning(f"群聊反馈样例处理暂未完成 ({type(exc).__name__})")
            finally:
                self.save()
        await self.refresh(g, records)
        data["finished"] = int(time.time())
        self.save()
        logger.info(
            f"群聊反馈核对完成，候选 {len(picks)}，已验证手法 {sum(r['status'] == 'method_verified' for r in records.values())}，已采纳 {sum(r['status'] == 'approved' for r in records.values())}"
        )

    async def assess(self, g, token, item, record, today):
        model = await self.provider("style_feedback_provider_id", g)
        result = _model_json(
            await _generate(
                self.context,
                model,
                self.guidance("style_feedback_instructions"),
                {**item, "手法": METHODS},
            ),
            900,
        )
        try:
            await self.plugin.weights.apply(token, item)
        except Exception as exc:
            logger.warning("视频手法反馈未记分 (%s)", type(exc).__name__)
        kind, method = classify(result, item)
        record["status"] = kind
        if method:
            record["method"] = method
        if kind != "positive":
            return
        if sum(bool(r.get("blind_started")) for r in today) >= number(
            self.cfg, "style_feedback_blind_limit", 2, 5
        ):
            record["status"] = "budget"
            return
        source = {
            "title": "群聊接梗",
            "topic": method,
            "excerpt": "群友："
            + item["上文"]
            + "\n当前角色："
            + item["机器人的回复"]
            + "\n反馈："
            + item["群友反馈"],
        }
        sample = await distill_style(
            self.context,
            await self.provider("zhihu_learning_provider_id", g),
            source,
            instructions=self.guidance("style_distill_instructions"),
            example_provider=await self.provider("style_example_provider", g),
            example_prompt=self.guidance("style_example_instructions"),
            screening={"axis": "meme", "evidence": result["anchor"], "reason": method},
        )
        if (
            not sample
            or any(PRIVATE.search(s) for s in sample.values())
            or any(
                s[i : i + 6] in source["excerpt"]
                for s in sample.values()
                for i in range(len(s) - 5)
            )
        ):
            record["status"] = "filtered"
            return
        try:
            validate_external_style(self.context, sample)
        except ValueError:
            record["status"] = "filtered"
            return
        from .partners import choose_questions

        tasks = choose_questions(self.cfg, self.arc.style_defaults, token)
        if any(sample["expression"] in t or sample["situation"] in t for t in tasks):
            record["status"] = "overlap"
            return
        record["blind_started"] = True
        self.save()
        outcome = await blind_style_test(
            self.context,
            await self.provider("style_blind_reply_provider_id", g),
            await self.provider("style_blind_test_provider_id", g),
            sample,
            tasks=tasks,
            minimum_wins=number(self.cfg, "style_blind_min_wins", 2, len(tasks)),
            reply_instructions=self.guidance("style_blind_reply_instructions"),
            judge_instructions=self.guidance("style_blind_judge_instructions"),
        )
        record["blind"] = {
            k: v
            for k, v in outcome.items()
            if k in ("passed", "wins", "losses", "ties") and type(v) in (int, bool)
        }
        if not outcome["passed"]:
            record["status"] = "blind_rejected"
            return
        if not self.coop.examples():
            record["status"] = "method_verified"
            self.save()
            return
        record.update(status="saving", sample=sample)
        self.save()
        await self.publish(g, token, record)

    async def publish(self, g, token, record):
        if (
            not self.enabled()
            or not self.coop.examples()
            or g not in self.arc._learning_groups()
            or record.get("blind", {}).get("passed") is not True
        ):
            return
        args = (g, "qq", record["method"], "qq-feedback:" + token, record["sample"])
        if not record.get("review"):
            record["review"] = await submit_external_style(self.context, *args)
            self.save()
        record["status"] = await adopt_external_style(
            self.context, record["review"], *args, blind_passed=True
        )
        if record["status"] == "approved":
            record.pop("failure", None)
        record.pop("sample", None)
        self.save()

    async def refresh(self, g, records):
        if not self.coop.examples():
            self.cards.pop(g, None)
            return
        from sqlalchemy import select

        model = _style_review_model(self.context)
        service = _learning_service(self.context)
        accepted = {
            int(r["review"]): (k, r)
            for k, r in records.items()
            if r["status"] == "approved"
        }
        pool = []
        if accepted:
            async with service._db.get_session() as session:
                found = await session.execute(
                    select(model).where(
                        model.id.in_(accepted.keys()),
                        model.type == "style_learning",
                        model.group_id == g,
                        model.status == "approved",
                    )
                )
                for row in found.scalars():
                    k, r = accepted[row.id]
                    match = _verified_external_pattern(
                        row,
                        service,
                        _style_source("qq", r["method"], "qq-feedback:" + k),
                    )
                    if match:
                        pool.append((r["method"], r["at"], match))
        self.cards[g] = pool

    def advice(self, g):
        if not self.enabled():
            return "", None
        records = self.state.get(self.group_key(g), {}).get("events", {}).values()
        now = time.time()
        # An explicit rebuff temporarily dampens that specific move in this group.
        avoid = {
            r["method"]
            for r in records
            if r["status"] == "negative" and now - r["observed"] < 7 * DAY
        }
        scores = {}
        for record in records:
            method = record.get("method")
            age = now - record["at"]
            if (
                record["status"] == "method_verified"
                and record.get("blind", {}).get("passed") is True
                and method in METHODS
                and method not in avoid
                and 0 <= age < 30 * DAY
            ):
                scores[method] = scores.get(method, 0) + 1 / (1 + age / (7 * DAY))
        for method, stamp, _ in self.cards.get(g, []):
            if method not in avoid and now - stamp < 30 * DAY:
                scores[method] = scores.get(method, 0) + 1 / (
                    1 + (now - stamp) / (7 * DAY)
                )
        lines = []
        if avoid:
            lines.append("近期本群有人不喜欢，少用：" + "、".join(sorted(avoid)[:3]))
        if scores:
            lines.append(
                "本群反馈和盲评通过的手法，情境贴合才考虑："
                + "、".join(sorted(scores, key=scores.get, reverse=True)[:3])
            )
        return "。".join(lines), scores

    def example(self, g, scores):
        if not scores:
            return None
        pool = sorted(
            (
                x
                for x in self.cards.get(g, [])
                if x[0] in scores and time.time() - x[1] < 30 * DAY
            ),
            key=lambda x: (scores[x[0]], x[1]),
            reverse=True,
        )[:6]
        if not pool:
            return None
        n = self.rotation.get(g, 0)
        self.rotation[g] = n + 1
        return pool[(n // 2) % len(pool)][2] if n % 2 == 0 else None
