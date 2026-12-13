"""Accept anonymized public conversation samples from the Tieba reader."""

import json
import re

from .zhihu_learning import quoted_source

DEFAULT_FORUMS = ()
_NAME = re.compile(r"[0-9a-f]{24}\.json")
_URL = re.compile(r"https://tieba\.baidu\.com/p/[1-9][0-9]{0,19}\?pid=[1-9][0-9]{0,19}")


def read_inbox(directory, forums):
    if not isinstance(forums, (list, tuple)):
        return
    allowed = {
        name + ("" if name.endswith("吧") else "吧")
        for forum in forums
        if isinstance(forum, str) and (name := forum.strip())
    }
    for path in directory.iterdir() if directory.is_dir() else ():
        if not _NAME.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        try:
            with path.open(encoding="utf-8") as handle:
                payload = handle.read(16001)
            record = json.loads(payload) if len(payload) <= 16000 else None
        except OSError:
            continue
        except ValueError:
            record = None
        if not isinstance(record, dict) or any(
            not isinstance(record.get(key), str)
            for key in ("url", "topic", "title", "excerpt")
        ):
            yield path, "", None
            continue
        url = record["url"]
        forum = record["topic"].strip()
        if forum and not forum.endswith("吧"):
            forum += "吧"
        if not _URL.fullmatch(url) or forum not in allowed:
            yield path, "", None
            continue
        source = quoted_source(forum, record["title"], record["excerpt"])
        if source and isinstance(record.get("visual"), str):
            source["visual"] = record["visual"][:200]
        yield path, url, source
