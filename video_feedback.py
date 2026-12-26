"""Group-local attribution. Persist counters only, never raw QQ messages."""

import time

from .learning_config import choose, generate, instructions
from .public_voice import file_for, scope
from .video_store import digest, read, write
from .zhihu_learning import _model_json


class Weights:
    def __init__(self, p):
        self.p = p
        self.path = p.catalog.directory / "video-weights.json"
        self.rows = read(self.path)
        self.turns = {}
        self.stats = {}

    def count(self, stage):
        # No event data, user IDs or content. Counters reset on plugin reload.
        counters = self.stats.setdefault(scope(self.p.config), {})
        counters[stage] = counters.get(stage, 0) + 1

    def key(self, origin, url):
        return digest(scope(self.p.config) + "|" + origin + "|" + url)

    def enabled(self):
        return self.p.config.get("bili_weight_enabled") and self.p.feedback.enabled()

    def weight(self, origin, url):
        if not self.enabled():
            return 1.0
        x = self.rows.get(self.key(origin, url))
        if not x:
            return 1.0
        now = time.time()
        if x.get("review") or x.get("held", 0) > now:
            return 0.0
        days = max(1, min(180, int(self.p.config["bili_weight_days"])))
        decay = max(0, 1 - (now - x["last"]) / (days * 86400))
        return max(
            0.25,
            min(
                1.65,
                1
                + x.get("score", 0) * decay
                - 0.28 * max(0, 1 - (now - x.get("used", 0)) / 3600),
            ),
        )

    def offered(self, event, shared):
        if not self.enabled():
            return
        content = shared.get("引文", "")
        trick = shared.get("接梗思路", "")
        if not trick and not content.startswith("已通过跨话题盲测"):
            return
        from .voice_examples import examples, render
        match = [
            (url, v["sample"]["technique"])
            for url, v in read(file_for(self.p)).items()
            if v["platform"] == "bili"
            and (
                render(examples(v)) in (trick, content.removeprefix("已通过跨话题盲测 · ")) and examples(v)
            )
        ]
        if len(match) == 1 and hasattr(event, "set_extra"):
            event.set_extra("_today_method", (scope(self.p.config), *match[0]))
            self.count("offered")

    def sent(self, event, g, now, saved=None):
        saved = saved or self.p.feedback.coop.sent.get(g)
        mark = getattr(event, "get_extra", lambda *a: None)("_today_method", None)
        if (
            not saved
            or not mark
            or mark[0] != scope(self.p.config)
            or not self.enabled()
        ):
            return
        self.turns = {k: v for k, v in self.turns.items() if now - v[0] < 7800}
        origin = str(event.unified_msg_origin)
        if saved[4] in self.turns:
            return
        self.turns[saved[4]] = (now, origin, mark)
        row = self.rows.setdefault(
            self.key(origin, mark[1]), dict(last=now, score=0, n=0)
        )
        row.update(used=now, group=self.p.feedback.group_key(g), sent=row.get("sent", 0) + 1, persona=mark[0])
        write(self.path, self.rows)

    async def apply(self, token, item):
        link = self.turns.get(token)
        if not link or not self.enabled():
            return
        at, origin, (sid, url, tech) = link
        if sid != scope(self.p.config) or time.time() - at > 7800:
            return
        self.count("linked")
        cfg = self.p.config
        r = _model_json(
            await generate(
                self.p.context,
                choose(cfg, "bili_feedback_provider"),
                instructions(self.p.context, cfg, "style_bili_feedback") + "\n核对回复是否真的用了该手法，指出原话落点。只有同词、同话题或群友接了别人的话，返回 kind=neutral，不计分。",
                dict(item, 手法=tech),
            ),
            800,
        )
        if not isinstance(r, dict):
            return
        signal = r.get("kind")
        if signal not in ("positive", "negative", "serious"):
            return
        for k, t in (("anchor", "机器人的回复"), ("evidence", "群友反馈")):
            if (
                not isinstance(r.get(k), str)
                or len(r[k].strip()) < 2
                or r[k] not in item[t]
            ):
                return
        if sid != scope(cfg):
            return
        key = self.key(origin, url)
        now = time.time()
        row = self.rows.setdefault(key, dict(last=now, score=0, n=0))
        if row.get("token") == digest(token) and signal != "serious":
            return
        if signal == "serious":
            row["held"] = now + 86400
            row["review"] = True
            row["reference"] = digest(url)
            row["persona"] = sid
        row.update(
            last=now,
            n=row["n"] + 1,
            token=digest(token),
            score=max(
                -0.7,
                min(
                    0.65,
                    row["score"] * 0.85 + (0.13 if signal == "positive" else -0.35),
                ),
            ),
        )
        write(self.path, self.rows)
        self.count("assessed")
        self.turns.pop(token, None)

    async def reassess(self):
        # Recheck only the public method. Group messages never become examination material.
        import asyncio
        import random

        from .zhihu_learning import blind_style_test

        cfg = self.p.config
        if not self.enabled() or not cfg.get("style_feedback_blind_limit"):
            return
        for row in self.rows.values():
            if (
                not row.get("review")
                or row.get("persona") != scope(cfg)
                or time.time() < row.get("next", 0)
            ):
                continue
            from .voice_examples import render, examples
            sample = next(
                (
                    render(examples(v))
                    for url, v in read(file_for(self.p)).items()
                    if digest(url) == row["reference"]
                ),
                None,
            )
            if not sample:
                continue
            feedback = self.p.feedback
            from datetime import datetime

            from .qq_feedback import ZONE, number

            group = row.get("group")
            if group not in {
                feedback.group_key(g) for g in feedback.arc._learning_groups()
            }:
                continue
            today = datetime.now(ZONE).date().isoformat()
            events = feedback.state.get(group, {}).get("events", {})
            count = sum(
                bool(r.get("blind_started"))
                for r in events.values()
                if r.get("day") == today
            )
            if count >= number(cfg, "style_feedback_blind_limit", 2, 5):
                continue
            token = digest("review|" + group + "|" + row["reference"] + "|" + today)
            if token in events:
                continue
            events[token] = dict(
                at=int(time.time()),
                observed=int(time.time()),
                day=today,
                status="video_recheck",
                blind_started=True,
                attempt=0,
            )
            feedback.save()
            row["next"] = time.time() + 86400
            write(self.path, self.rows)
            pool = (
                cfg["style_blind_tasks"]
                or self.p.learning_defaults["style_blind_tasks"]
            )
            n = min(len(pool), max(2, int(cfg["blind_task_count"])))
            control = random.choice(
                cfg["bili_control_pool"] or [cfg["style_bili_control"]]
            )
            async with asyncio.timeout(480):
                result = await blind_style_test(
                    self.p.context,
                    choose(cfg, "style_blind_reply_provider_id"),
                    choose(cfg, "style_blind_test_provider_id"),
                    sample,
                    tasks=random.sample(pool, n),
                    minimum_wins=min(int(cfg["style_blind_min_wins"]), n),
                    reply_instructions=instructions(
                        self.p.context, cfg, "style_blind_reply_instructions"
                    ),
                    judge_instructions=instructions(
                        self.p.context, cfg, "style_blind_judge_instructions"
                    ),
                    control_task=control,
                )
            row.update(
                review=False,
                held=0
                if result["passed"]
                else time.time() + 86400 * int(cfg["bili_weight_days"]),
                review_passed=bool(result["passed"]),
            )
            write(self.path, self.rows)
            break
