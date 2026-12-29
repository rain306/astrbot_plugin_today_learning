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


def evidence_hint(text):
    """Separate requests for evidence from banter without dropping the history."""
    s = text.strip().rstrip("？！!?。~～ ")
    if not s or len(s)>120:
        return ""
    if re.search(r"(?:合着|所以|原来|看来|你这).{0,5}(?:你)?(?:根本|压根|就|也)?没(?:数|看|查|听|做|算|试|读|记|发|弄)",s):
        return "先核实质疑。没有证据就承认刚才在吹牛，不再编做过一半或大概做过。拿被当场抓包的自己开涮，半句就收。"
    if re.search(r"什么意思|啥意思|什么含义|怎么理解|啥含义|怎么解释", s) and not re.search(r"你(?:这|到底|又|几个)|你是|你想|你说这|几个意思|活着|还聊|没什么意思", s):
        return "日常问词，只给最常用的意思，一句短话足够。不要展开词源工艺。若在问梗，结合原句再说另一层；只有音近、缺语境就别认定是黑话，更别替人猜动机。"
    if (re.search(r"多少(?:次|遍|条|回)|几(?:次|遍|条|回)|数一下|数一数|统计一下", s)
            and re.search(r"你|我|刚才|前面|之前|至今|刚刚|一共|记录|总共", s)
            and not re.search(r"还有几|有几个意思|得[说讲问]几|要[说讲问]几|几次了还|几次方|能有几|我有几个|能吃几个",s)):
        return "对方要核实数量。先分清谁对谁做了什么，只报可核实范围内的数；缺记录直说没数全，别编数或比较多少。用一句短话说完，别教人怎么查。"
    if re.search(r"(?:之前|刚才|上次|昨天|前面|你说过).{0,20}(?:寄|发送|发的|办的|订的|答应|承诺|下单|完成|到哪|进度)", s):
        return "对方在核实过去的操作，只认记录或工具回执。没有依据就用一句短话说没查到，不推责、不补操作建议。"
    return ""
