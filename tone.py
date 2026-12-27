"""Pick a normal response only on clear social and practical signals."""

import re

_GREETING = re.compile(
    r"(?:(?:好(?:哒|嘞|的|呀|啊)?|行|嗯嗯?|收到|明白了|知道了)[，,。！!\s]+)?"
    r"(?:大家|各位|朋友们|你们)?(?:你好|您好|在吗|早安|早|早上好|中午好|午安|下午好|晚上好|晚安|晚安好梦|回头见|拜拜|再见|谢了|谢谢|多谢|辛苦了)"
    r"(?:大家|你|您|啦|啊|哈|呀|哇|咯|哦|哟|喽|呢|鸭|各位|了|[～~。？！!?,，…、\s])*"
)
_GOODNIGHT = re.compile(
    r"(?:我)?(?:先|要|去|准备|先去)?(?:睡|睡觉|休息|下线|走)(?:啦|了|咯)?[，,。 ]*(?:晚安|拜拜|回头见)[呀啦~～。！!\s]*"
)
_ASK = re.compile(r"如何|怎样|怎么(?:样)?|(?:能|可以|方便)(?:帮忙)?(?:总结|概括|翻译|设置|演示)|在哪(?:里|儿)?|哪里|能不能|能否|可不可以|有没(?:有)?办法|教教我|请教")
_TASK = re.compile(
    r"设置|配置|打开|关(?:闭|掉)|开启|启动|重启|安装|卸载|更新|升级|恢复|重置|备份|部署|连接|登录|注册|"
    r"导[出入]|下载|上传|保存|复制|粘贴|修改|替换|换[掉成]|固定|冻结|取消|清[理空]|删除|"
    r"截图|打印|调整|添加|插入|撤销|重命名|切换|压缩|解压|查询|排版|同步|概括|翻译|总结|"
    r"新建|创建|合并|拆分|转(?:换|成)|找回|编码|解码|格式化|加密|选中|绑定|调试"
)
_NEEDS_HELP = re.compile(
    r"打不开|登不[上了]|连不上|找不到(?:入口|选项|设置)|无(?:响应|法启动|法打开|法登录)|"
    r"闪退|死机|卡死|没反应|黑屏|蓝屏|崩溃|报错"
)
_STOP = re.compile(
    r"(?:别|不要|不想|不许|能不|不准)(?:再|拿.{0,9}|跟我|对我|这么|继续|老是|给我){0,2}"
    r"(?:损[我他她人]|开.{0,5}玩笑|阴阳|调侃|玩梗|抖机灵|挖苦|猜(?:是|谁|他|她|我)|拿我开涮)|"
    r"(?:真|很|有点|挺|特别)(?:难受|伤心|难过|低落|失落|焦虑|害怕|不好受|崩溃|心累)|"
    r"(?:刚|又|我|刚刚|刚才)失业了|只想找人说说话|(?:不用|别再?|不要)猜(?:人|对象|身份|名字|了|是谁|谁|对方)"
)


def quiet_reason(text):
    text = text.strip()
    if not text:
        return ""
    if _GREETING.fullmatch(text) or _GOODNIGHT.fullmatch(text):
        return "greeting"
    if _STOP.search(text):
        return "care"
    if (_ASK.search(text) and (_TASK.search(text) or _NEEDS_HELP.search(text))):
        return "help"
    return ""


def has_group_memory(prompt):
    """Recognize only one GCP envelope, without extracting any member text."""
    start = "\n\n=== 背景信息 ===\n"
    end = "\n\n(这些信息可能对理解当前对话有帮助，请自然地融入到你的回答中，而不要明确提及)"
    if not isinstance(prompt, str) or prompt.count(start) != 1 or prompt.count(end) != 1:
        return False
    return bool(prompt.index(start) + len(start) < prompt.index(end))


_LINE = re.compile(
    r"(?m)^(?:【📦近期未回复】 )?(?:\[[^\n\]]{1,40}\] )?"
    r"(?:【禁止重复-你的历史回复】)?[^\n]{1,80}?\(ID:([0-9]{1,20})\):[ \t]"
)


def mark_speakers(prompt, sender, bot):
    """Label recent GCP headers in this request only. Keep every message intact."""
    start = "=== 历史消息上下文 ==="
    end = "=== 以上全部是历史消息，你已经处理过了，不要重复回答 ==="
    sender, bot = str(sender), str(bot)
    if (not isinstance(prompt, str) or prompt.count(start) != 1 or prompt.count(end) != 1
            or sender == bot or not sender.isdigit() or not bot.isdigit()):
        return prompt
    prefix, _, rest = prompt.partition(start)
    history, marker, suffix = rest.partition(end)
    if not marker or "〔本轮对方〕" in history or "〔其他群友〕" in history:
        return prompt
    rows = list(_LINE.finditer(history))[-6:]
    if not rows or not any(row[1] not in (sender, bot) for row in rows):
        return prompt
    for row in reversed(rows):
        label = "〔本轮对方〕" if row[1] == sender else "〔你自己〕" if row[1] == bot else "〔其他群友〕"
        history = history[:row.start()] + label + history[row.start():]
    return prefix + start + history + end + suffix


_ADDRESS = re.compile(
    r"(?:[\w·]{1,8}[、，,！!\s]*)?你这(?:家伙|小子|玩意儿?|东西|货)"
    r"[啊哟呀哈啦呢哦嘛~～…。，、！!?\s]*"
)


def playful_address(text):
    """A stand-alone tease, without classifying a question or a quotation as one."""
    return len(text) <= 16 and bool(_ADDRESS.fullmatch(text.strip()))


def without_presets(prompt, manager, name):
    """Match Group Chat Plus's exact, terminal copy of this persona's examples."""
    marker = "\n=== 预设对话 ===\n"
    if not isinstance(prompt, str) or prompt.count(marker) != 1 or not prompt.endswith("\n\n"):
        return prompt
    get = getattr(manager, "get_persona_v3_by_id", None)
    if not callable(get):
        return prompt
    try:
        current = get(name)
        if not isinstance(current, dict) or current.get("name") != name:
            return prompt
        dialogs = current.get("_begin_dialogs_processed")
        if not isinstance(dialogs, (list, tuple)) or not dialogs:
            return prompt
        lines = []
        for item in dialogs:
            role = {"user": "用户", "assistant": "AI"}[item["role"]]
            if not isinstance(item["content"], str):
                return prompt
            lines.append(f"{role}: {item['content']}")
    except Exception:
        return prompt
    prefix, _, tail = prompt.partition(marker)
    if not prefix.strip() or tail != "\n".join(lines) + "\n\n":
        return prompt
    return prefix


def focus_address(prompt, sender, nick):
    """Keep sender IDs and all chat content. De-emphasize GCP's repeated nickname."""
    sender = str(sender)
    if (not isinstance(prompt, str) or not sender.isdigit() or not isinstance(nick, str)
            or not nick or len(nick) > 80 or "\n" in nick or "\r" in nick):
        return prompt
    def headers(label):
        return (
            f"\n\n[系统信息-当前对话对象] {label}（ID:{sender}）\n"
            f"注意：历史中有多个用户发言，你是和 {label} 在对话，围绕ta的话题展开回复。\n",
            f"\n\n[对话对象确认] 你正在和 {label}（ID:{sender}）对话，",
        )
    head, tail = headers(nick)
    split = "=== 以上全部是历史消息，你已经处理过了，不要重复回答 ==="
    if any(prompt.count(x) != 1 for x in (head, tail, split)):
        return prompt
    if not prompt.index(head) < prompt.index(split) < prompt.index(tail):
        return prompt
    first, last = headers("本轮群友")
    prompt = prompt.replace(head, first, 1).replace(tail, last, 1)
    start = "=== 历史消息上下文 ==="
    if prompt.count(start) == 1 and prompt.index(first) < prompt.index(start) < prompt.index(split):
        prefix, _, rest = prompt.partition(start)
        history, _, suffix = rest.partition(split)
        tag = f"{nick}(ID:{sender}):"
        for row in reversed(list(_LINE.finditer(history))):
            if row[1] == sender and row[0].endswith(tag + " "):
                pos = row.end() - len(tag) - 1
                history = history[:pos] + "本轮群友" + history[pos + len(nick):]
        prompt = prefix + start + history + split + suffix
    return prompt
