"""Local records for material explicitly added to the knowledge base."""

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_TEXT_CHARS = 60_000
PUBLIC_QUERY_KEYS = {
    "__biz",
    "mid",
    "idx",
    "sn",
    "id",
    "aid",
    "bvid",
    "aweme_id",
    "illust_id",
    "book_id",
    "feed_id",
    "post_id",
    "real_oid",
    "tid",
    "appid",
    "cellid",
    "subid",
    "topicId",
    "article_id",
    "p",
    "v",
    "q",
}


def source_url(url: str) -> str:
    """Keep the share target and omit tracking and access values from records."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return ""
    if (
        parts.scheme not in {"https", "http"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or any(char.isspace() or char in "<>\\" for char in parts.netloc + parts.path)
    ):
        return ""
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    if port and (parts.scheme, port) not in {("http", 80), ("https", 443)}:
        host = f"{host}:{port}"
    parameters = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key in PUBLIC_QUERY_KEYS
    ]
    return urlunsplit(
        (parts.scheme, host, parts.path or "/", urlencode(parameters), "")
    )


def _one_line(text: str, limit: int = 240) -> str:
    return " ".join(text.split())[:limit]


def _markdown_inline(text: str) -> str:
    return re.sub(r"([\\`*_[\]<>#|])", r"\\\1", _one_line(text))


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, mode="w", encoding="utf-8", newline="\n", delete=False
    ) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(text)
            temp.flush()
            os.fsync(temp.fileno())
        except BaseException:
            temp.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class Catalog:
    def __init__(self, directory: Path):
        self.directory = directory

    def archive(self, document, url: str) -> tuple[str, str]:
        title = _one_line(document.title) or "未命名资料"
        platform = _one_line(document.platform) or "分享链接"
        author = _one_line(document.author)
        kind = _one_line(document.content_kind) or "公开分享"
        topic = _one_line(document.topic)
        text = document.text.strip()
        fields = (url, title, platform, author, kind, text)
        key_material = json.dumps(
            fields + (topic,) if topic else fields, ensure_ascii=False
        ).encode("utf-8")
        filename = f"link-{hashlib.sha256(key_material).hexdigest()}.md"
        path = self.directory / "documents" / filename
        if path.is_file():
            return filename, path.read_text(encoding="utf-8")
        captured = datetime.now(timezone.utc).isoformat(timespec="seconds")
        markdown = [
            f"# {_markdown_inline(title)}",
            "",
            f"- 平台：{_markdown_inline(platform)}",
            f"- 来源：<{url}>" if url else "- 来源：QQ 分享卡片",
            f"- 类型：{_markdown_inline(kind)}",
            f"- 收录时间：{captured}",
        ]
        if author:
            markdown.append(f"- 作者：{_markdown_inline(author)}")
        if topic:
            markdown.append(f"- 搜索主题：{_markdown_inline(topic)}")
        if text:
            markdown.extend(("", "## 资料正文", "", text[:MAX_TEXT_CHARS]))
            if len(text) > MAX_TEXT_CHARS:
                markdown.extend(("", "（正文仅保留前 60000 字符。）"))
        stored = "\n".join(markdown) + "\n"
        _atomic_text(path, stored)
        return filename, stored

    def _receipt(self, kb_id: str, filename: str) -> Path:
        folder = hashlib.sha256(kb_id.encode("utf-8")).hexdigest()
        return self.directory / "imports" / folder / (filename + ".json")

    def imported_document(self, kb_id: str, filename: str) -> str | None:
        try:
            receipt = json.loads(
                self._receipt(kb_id, filename).read_text(encoding="utf-8")
            )
        except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        document_id = receipt.get("document_id") if isinstance(receipt, dict) else None
        return document_id if isinstance(document_id, str) else None

    def mark_imported(self, kb_id: str, filename: str, document_id: str) -> None:
        receipt = json.dumps({"knowledge_base": kb_id, "document_id": document_id})
        _atomic_text(self._receipt(kb_id, filename), receipt + "\n")
