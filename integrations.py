import json
import re
import time
from dataclasses import dataclass
from importlib import import_module
from inspect import isawaitable
from urllib.parse import urlsplit

import httpx

from .catalog import source_url

_PARSER = "astrbot_plugin_multi_parser"
_MEMORY = "astrbot_plugin_livingmemory"
_LEARNING = "astrbot_plugin_self_learning"
_URL = re.compile(r'https?://[^\s<>"\u3000，。！？；、（）【】]+', re.IGNORECASE)
_GITHUB_REPOSITORY = re.compile(
    r"/([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)/([A-Za-z0-9_.-]{1,100})/?"
)


class IntegrationError(Exception):
    """A message suitable to show in the originating chat."""


@dataclass(frozen=True)
class ShareDocument:
    url: str
    platform: str
    title: str
    author: str
    text: str
    content_kind: str
    topic: str = ""
    pictures: tuple = ()


def _active_plugin(context, name, label):
    entry = context.get_registered_star(name)
    if entry is None or not entry.activated or entry.star_cls is None:
        raise IntegrationError(f"请先安装并启用{label}。")
    return entry.star_cls


def _share_urls(source):
    urls = [
        url.rstrip(".,;!?)]}")
        for url in (*source.json_urls, *_URL.findall(source.text))
    ]
    return list(dict.fromkeys(url for url in urls if url))


async def _github_public_metadata(link: str) -> ShareDocument | None:
    parts = urlsplit(link)
    match = _GITHUB_REPOSITORY.fullmatch(parts.path)
    if parts.netloc not in {"github.com", "www.github.com"} or not match:
        return None
    owner, repo = match.groups()
    if repo in {".", ".."}:
        return None
    endpoint = f"https://api.github.com/repos/{owner}/{repo}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "DSH-Link-Library",
    }
    try:
        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
            response = await client.get(
                endpoint, headers=headers, follow_redirects=False
            )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("private") is not False:
        return None
    title = data.get("full_name")
    if not isinstance(title, str) or title.casefold() != f"{owner}/{repo}".casefold():
        return None
    lines = [f"仓库：{title}"]
    description = data.get("description")
    if isinstance(description, str) and description.strip():
        lines.append(description.strip()[:2000])
    language = data.get("language")
    if isinstance(language, str) and language.strip():
        lines.append(f"主要语言：{language.strip()[:60]}")
    return ShareDocument(link, "GitHub", title, owner, "\n\n".join(lines), "公开仓库")


async def _parse_context(event, supplied_link, messages, share_tool, contracts):
    if supplied_link:
        return contracts.ParseContext(text=supplied_link)

    reply = messages.quoted_message(event)
    if reply is None:
        return messages.extract_context(event)

    source = messages.context_from_segments(
        reply.chain or [],
        reply.message_str or reply.text or "",
    )
    if not _share_urls(source) and event.get_platform_name() == "aiocqhttp":
        reply_id = str(reply.id)
        if not reply_id.isdecimal():
            raise IntegrationError("无法读取这条引用消息。")
        params = {"self_id": event.get_self_id()} if event.get_self_id() else {}
        raw = await share_tool.OneBotGateway.call(
            event,
            "get_msg",
            message_id=int(reply_id),
            **params,
        )
        if not isinstance(raw, dict) or not share_tool._same_chat(raw, event):
            raise IntegrationError("无法读取当前会话里的这条引用消息。")
        source = messages.context_from_segments(raw.get("message") or [])
    return source


async def read_share(context, event, supplied_link: str = "") -> ShareDocument:
    plugin = _active_plugin(context, _PARSER, "多平台内容解析")
    package = type(plugin).__module__.rsplit(".", 1)[0]
    try:
        messages = import_module(f"{package}.services.message_context")
        share_tool = import_module(f"{package}.services.parsing.share_tool")
        contracts = import_module(f"{package}.core.contracts")
        access = plugin._access_for_event(event)
    except (ImportError, AttributeError):
        raise IntegrationError("当前多平台内容解析版本与资料入库接口不兼容。") from None

    source = await _parse_context(event, supplied_link, messages, share_tool, contracts)
    urls = _share_urls(source)
    if len(urls) != 1:
        raise IntegrationError(
            "请提交一个支持的分享链接，或回复一条只含一个分享的消息。"
        )
    link = source_url(urls[0])
    if not link:
        raise IntegrationError("来源链接格式不正确。")

    token = share_tool.requested_image_number.set(0)
    try:
        with access.feature_scope():
            for parser in access.parsers(plugin.enabled_parsers()):
                if not await parser.match(source):
                    continue
                with share_tool.TemporaryFileRegistry.capture():
                    result = await parser.parse(source)
                    try:
                        if result.diagnostics.skipped:
                            continue
                        if result.diagnostics.error:
                            raise IntegrationError(
                                "该分享未能解析，请检查平台登录和链接是否可读。"
                            )
                        content = result.content
                        body = "\n\n".join(
                            dict.fromkeys(
                                line.strip()
                                for line in result.visible_text_lines
                                if line.strip()
                            )
                        )
                        if not (content.title.strip() or body):
                            if result.platform.strip().casefold() == "github":
                                github_document = await _github_public_metadata(link)
                                if github_document is not None:
                                    return github_document
                            raise IntegrationError(
                                "这条分享没有取到可收录的标题或文字。"
                            )
                        return ShareDocument(
                            url=link,
                            platform=result.platform,
                            title=content.title.strip(),
                            author=content.author.strip(),
                            text=body,
                            content_kind=content.content_type or "分享",
                        )
                    finally:
                        share_tool.cleanup_temporary_files(result)
    except share_tool.CookieAccessError:
        raise IntegrationError("该平台内容需要登录或当前平台凭据已失效。") from None
    finally:
        share_tool.requested_image_number.reset(token)
    raise IntegrationError("当前会话没有启用能读取这条分享的平台或内容类型。")


async def upload_knowledge(context, kb_id: str, filename: str, markdown: str) -> str:
    kb = await context.kb_manager.get_kb(kb_id)
    if kb is None:
        kb = await context.kb_manager.get_kb_by_name(kb_id)
    if kb is None:
        raise IntegrationError("找不到所选知识库，请在插件配置中重新选择。")

    async def existing_id():
        docs = await kb.list_documents(search=filename)
        return next((doc.doc_id for doc in docs if doc.doc_name == filename), "")

    if doc_id := await existing_id():
        return doc_id
    try:
        doc = await kb.upload_document(
            filename,
            markdown.encode("utf-8"),
            "md",
            chunk_size=kb.kb.chunk_size or 512,
            chunk_overlap=kb.kb.chunk_overlap
            if kb.kb.chunk_overlap is not None
            else 50,
        )
    except Exception:
        if doc_id := await existing_id():
            return doc_id
        raise
    return doc.doc_id


def _learning_service(context):
    plugin = _active_plugin(context, _LEARNING, "自学习插件")
    service = getattr(plugin, "remember_service", None)
    if service is None:
        raise IntegrationError("自学习插件尚未就绪，请稍后再试。")
    return service


def _group_id(event):
    group = str(event.get_group_id() or "")
    if not group:
        raise IntegrationError("请在需要收录的群里使用这条命令。")
    return group


async def remember_note(context, event, note: str, link: str) -> str:
    _active_plugin(context, _MEMORY, "LivingMemory")
    service = _learning_service(context)
    delegate = getattr(service, "_remember_via_livingmemory", None)
    if delegate is None:
        raise IntegrationError("当前自学习插件版本未提供 LivingMemory 委托接口。")
    if link:
        note = f"{note}\n来源 {link}"
    memory_id = await delegate(
        group_id=_group_id(event),
        sender_id=str(event.get_sender_id()),
        content=note,
        unified_origin=event.unified_msg_origin,
    )
    if not memory_id:
        raise IntegrationError(
            "LivingMemory 未保存这条记忆，请检查该群的记忆权限和委托状态。"
        )
    return f"已记入当前群的 LivingMemory（编号 {memory_id}）。"


async def add_style_sample(context, event, text: str) -> str:
    service = _learning_service(context)
    save_review = getattr(service, "_save_style_review", None)
    if save_review is None:
        raise IntegrationError("当前自学习插件版本未提供表达样例审查接口。")
    situation, expression = service._parse_pair(text)
    if not expression:
        situation, expression = "群友提供的表达样例", situation
    try:
        service._validate_sample(situation, expression)
    except ValueError:
        raise IntegrationError(
            "样例未通过自学习插件的语料检查。可使用「场景 => 表达」格式。"
        ) from None
    review_id = await save_review(
        group_id=_group_id(event),
        situation=situation,
        expression=expression,
        content=text,
    )
    if not review_id:
        raise IntegrationError("自学习插件未保存这条风格审查记录。")
    return f"已提交自学习风格审查（编号 {review_id}）。"


def style_group_origin(context, group_id: str, platform_id: str) -> str:
    service = _learning_service(context)
    known = getattr(service, "_group_id_to_unified_origin", {})
    origin = known.get(group_id, "") if isinstance(known, dict) else ""
    if platform_id:
        origin = f"{platform_id}:GroupMessage:{group_id}"
    if not re.fullmatch(r"[\w.-]+:GroupMessage:" + re.escape(group_id), origin):
        raise IntegrationError("今日多平台学习群会话未配置。")
    return origin


STYLE_SOURCES = {
    "bili": ("bili_public_v1", "B站公开视频"),
    "qq": ("qq_clip_feedback_v1", "QQ群聊反馈"),
    "zhihu": ("zhihu_theme_subscription", "知乎"),
    "tieba": ("tieba_forum_subscription", "贴吧"),
}


def _style_source(platform, topic, url):
    return {"source": STYLE_SOURCES[platform][0], "source_url": url, "topic": topic}


def standalone(context):
    e = context.get_registered_star(_LEARNING)
    if e is None or not e.activated:
        return True
    service = getattr(getattr(e, "star_cls", None), "remember_service", None)
    if service is None:
        return True
    db = getattr(service, "_db", None)
    if not all(
        callable(getattr(service, name, None))
        for name in ("_validate_sample", "_build_few_shots")
    ):
        return True
    if not all(
        callable(getattr(db, name, None))
        for name in ("get_session", "create_style_learning_review")
    ):
        return True
    # The upstream public context service is read-only. Never attempt an
    # approval if the installed review schema lacks the conditional-write fields.
    try:
        review = _style_review_model(context)
        if not all(
            hasattr(review, key)
            for key in (
                "id",
                "group_id",
                "type",
                "status",
                "metadata_",
                "learned_patterns",
                "few_shots_content",
                "reviewer_comment",
                "review_time",
            )
        ):
            return True
    except (ImportError, AttributeError, IntegrationError):
        return True
    return False


def local_id(group, platform, topic, url, sample):
    import hashlib

    content = json.dumps([group, platform, topic, url, sample], sort_keys=True)
    return "local-" + hashlib.sha256(content.encode()).hexdigest()[:24]


def validate_external_style(context, sample):
    if standalone(context):
        from .qq_feedback import PRIVATE

        if any(
            not isinstance(sample.get(k), str)
            or not 1 <= len(sample[k].strip()) <= 240
            or PRIVATE.search(sample[k])
            for k in ("situation", "expression", "technique")
        ):
            raise IntegrationError("样例格式不适合公开学习。")
        return
    _learning_service(context)._validate_sample(
        sample["situation"], sample["expression"]
    )


def _style_review_model(context):
    plugin = _active_plugin(context, _LEARNING, "自学习插件")
    package = type(plugin).__module__.rsplit(".", 1)[0]
    return import_module(f"{package}.models.orm").StyleLearningReview


def _verified_external_pattern(row, service, source):
    try:
        metadata = (
            json.loads(row.metadata_)
            if isinstance(row.metadata_, str)
            else row.metadata_
        )
        patterns = (
            json.loads(row.learned_patterns)
            if isinstance(row.learned_patterns, str)
            else row.learned_patterns
        )
        if not isinstance(metadata, dict) or any(
            metadata.get(key) != value for key, value in source.items()
        ):
            return None
        if (
            not isinstance(patterns, list)
            or len(patterns) != 1
            or not isinstance(patterns[0], dict)
        ):
            return None
        situation, expression = (
            patterns[0].get("situation"),
            patterns[0].get("expression"),
        )
        if not isinstance(situation, str) or not isinstance(expression, str):
            return None
        service._validate_sample(situation, expression)
        if row.few_shots_content == service._build_few_shots(situation, expression):
            return situation, expression
    except ValueError:
        return None


def _matches_external_review(row, service, platform, topic, url, sample):
    pattern = _verified_external_pattern(
        row, service, _style_source(platform, topic, url)
    )
    return pattern is not None and (
        sample is None or pattern == (sample["situation"], sample["expression"])
    )


async def submit_external_style(context, group_id, platform, topic, url, sample):
    if group_id.startswith("persona:") and standalone(context):
        validate_external_style(context, sample)
        return local_id(group_id, platform, topic, url, sample)
    from sqlalchemy import select

    service = _learning_service(context)
    review = _style_review_model(context)
    async with service._db.get_session() as session:
        result = await session.execute(
            select(review)
            .where(
                review.group_id == group_id,
                review.type == "style_learning",
                review.metadata_.contains(url, autoescape=True),
            )
            .order_by(review.id)
        )
        for row in result.scalars():
            if _matches_external_review(row, service, platform, topic, url, sample):
                return str(row.id)

    situation, expression = sample["situation"], sample["expression"]
    label = "群聊反馈" if platform == "qq" else f"{STYLE_SOURCES[platform][1]}公开素材"
    review_id = await service._db.create_style_learning_review(
        {
            "type": "style_learning",
            "group_id": group_id,
            "timestamp": time.time(),
            "learned_patterns": [
                {
                    "situation": situation,
                    "expression": expression,
                    "weight": 1.0,
                    "confidence": 0.65,
                }
            ],
            "few_shots_content": service._build_few_shots(situation, expression),
            "description": f"{label} · {topic} · {sample['technique']}",
            "metadata": _style_source(platform, topic, url),
        }
    )
    if not review_id:
        raise IntegrationError("自学习未保存外部表达审查。")
    return str(review_id)


async def adopt_external_style(
    context, review_id, group_id, platform, topic, url, sample, *, blind_passed
):
    """Publish a verified review to the native group-scoped few-shot pool."""
    if group_id.startswith("persona:") and standalone(context):
        validate_external_style(context, sample)
        return (
            "approved"
            if blind_passed is True
            and review_id == local_id(group_id, platform, topic, url, sample)
            else "skipped"
        )
    from sqlalchemy import select, update

    if blind_passed is not True or not re.fullmatch(r"[1-9][0-9]*", str(review_id)):
        return "skipped"
    service = _learning_service(context)
    review = _style_review_model(context)
    scope = (
        review.id == int(review_id),
        review.group_id == group_id,
        review.type == "style_learning",
    )
    async with service._db.get_session() as session:
        result = await session.execute(select(review).where(*scope))
        row = result.scalar_one_or_none()
        if (
            row is None
            or row.status not in {"pending", "approved"}
            or not _matches_external_review(row, service, platform, topic, url, sample)
        ):
            return "skipped"
        if row.status == "approved":
            return "approved"
        result = await session.execute(
            update(review)
            .where(
                *scope,
                review.status == "pending",
                review.metadata_ == row.metadata_,
                review.learned_patterns == row.learned_patterns,
                review.few_shots_content == row.few_shots_content,
            )
            .values(
                status="approved",
                reviewer_comment=f"{STYLE_SOURCES[platform][1]}盲评通过后自动采纳",
                review_time=time.time(),
            )
        )
        if result.rowcount != 1:
            raise IntegrationError("外部表达审查记录已变更，将重新核对。")
        await session.commit()
    return "approved"


async def approved_external_pattern(context, group_id, platforms):
    if standalone(context):
        return None
    from sqlalchemy import or_, select

    service = _learning_service(context)
    review = _style_review_model(context)
    sources = [STYLE_SOURCES[platform][0] for platform in platforms]
    if not sources:
        return None
    async with service._db.get_session() as session:
        result = await session.execute(
            select(review)
            .where(
                review.group_id == group_id,
                review.type == "style_learning",
                review.status == "approved",
                or_(
                    *(
                        review.metadata_.contains(source, autoescape=True)
                        for source in sources
                    )
                ),
            )
            .order_by(review.review_time.desc(), review.id.desc())
            .limit(4)
        )
        for row in result.scalars():
            for source in sources:
                if pattern := _verified_external_pattern(
                    row, service, {"source": source}
                ):
                    return pattern
    return None


async def remember_external_style(
    context, group_id, origin, platform, topic, url, sample, *, blind_passed
):
    if blind_passed is not True:
        raise IntegrationError("外部表达样例尚未通过盲测。")
    service = _learning_service(context)
    delegated = service._feature_delegation.should_delegate_memory()
    if isawaitable(delegated):
        delegated = await delegated
    if not delegated:
        raise IntegrationError("自学习未启用 LivingMemory 委托。")
    plugin = _active_plugin(context, _MEMORY, "LivingMemory")
    engine = getattr(getattr(plugin, "initializer", None), "memory_engine", None)
    if engine is None:
        engine = getattr(plugin, "memory_engine", None)
    if engine is None:
        raise IntegrationError("LivingMemory 尚未就绪。")
    get_config = service._livingmemory_config_getter(plugin)
    allowed = service._is_livingmemory_allowed(
        get_config,
        group_id=group_id,
        sender_id="",
        unified_origin=origin,
    )
    if isawaitable(allowed):
        allowed = await allowed
    if not allowed:
        raise IntegrationError("LivingMemory 未授权保存此群的外部表达笔记。")
    session_id = service._resolve_livingmemory_session_id(
        plugin=plugin,
        group_id=group_id,
        unified_origin=origin,
        sender_id="",
    )
    if isawaitable(session_id):
        session_id = await session_id
    if session_id != origin:
        raise IntegrationError("LivingMemory 当前会话范围与今日多平台学习群不一致。")
    persona_id = await service._resolve_livingmemory_persona_id(
        group_id=group_id, unified_origin=origin
    )
    if get_config("filtering_settings.use_persona_filtering", True) and not persona_id:
        raise IntegrationError("LivingMemory 未找到此群使用的人格。")
    label = STYLE_SOURCES[platform][1]
    note = f"外部表达素材（{label} · {topic}）。手法：{sample['technique']}\n来源 {url}"
    if platform == "bili":
        note = f"视频创作参考（{topic}），非真实经历。{sample['insight']}\n来源 {url}"
    memory_id = await engine.add_memory(
        note,
        session_id=session_id,
        persona_id=persona_id,
        importance=0.55,
        metadata={
            **_style_source(platform, topic, url),
            "category": "external_style_idea",
        },
    )
    if not memory_id:
        raise IntegrationError("LivingMemory 未保存外部表达笔记。")
    return str(memory_id)
