<div align="center">

<img src="logo.png" alt="今日多平台学习图标" width="118">

# 今日多平台学习

![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB) ![AstrBot](https://img.shields.io/badge/AstrBot-4.30.4%20to%204.x-5865F2) ![MIT](https://img.shields.io/badge/License-MIT-19966B) ![Release](https://img.shields.io/github/v/release/rain306/astrbot_plugin_today_learning)

目前接入贴吧、知乎、B 站和 QQ 群，其他平台等待接入中。

[下载安装包](https://github.com/rain306/astrbot_plugin_today_learning/releases/latest) · [安装提示词](#给大模型的安装提示词) · [反馈问题](https://github.com/rain306/astrbot_plugin_today_learning/issues)

</div>

## v1.0.1 本次更新

- 插件市场分类调整为「AI 对话」。
- 移除表情联动中未使用的日志记录器，兼容 AstrBot 插件日志规范。

[查看版本记录](CHANGELOG.md)

## 安装

1. 按 [AstrBot 安装指南](https://docs.astrbot.app/) 部署 AstrBot 4.30.4 或更新的 4.x 版本。建议 Python 3.12 或以上。Docker 用户请持久化 /AstrBot/data。
2. 在 WebUI 打开「插件 → 安装插件」，粘贴 https://github.com/rain306/astrbot_plugin_today_learning ，或上传 Release 中的 astrbot_plugin_today_learning.zip。Windows 和 Linux 共用安装包。
3. 等待依赖安装完成，打开已安装插件的配置页。手动安装时，将包含 main.py 的目录放入 data/plugins/astrbot_plugin_today_learning，在 AstrBot 使用的 Python 环境执行 python -m pip install -r data/plugins/astrbot_plugin_today_learning/requirements.txt，再重载插件。
4. 在 AstrBot 的模型服务中添加对话模型并设为默认。进入插件的功能页查看运行概览和联动状态。两款「今日」插件可以分别安装。

凭据文件放在运行环境的 data/plugin_data/astrbot_plugin_today_learning/ 目录中，仅允许运行账号读取。Docker 用户将文件放在对应挂载卷。环境变量由 AstrBot 进程读取，更改后重启该进程。重载前先保存配置。

## 快速开始


1. 在全局设置选择共享人格。留空跟随 AstrBot 默认人格。分析与写作模型留空时沿用主模型，筛选、出题、作答、裁判和复核可分别指定模型和提示词。
2. 开启表达学习、自动采纳和需要的数据源。公开素材通过筛选和盲评后进入语料库。需要记忆时开启记忆功能。普通盲评默认抽三题，每轮可选二至八题。
3. 在原文记忆中选择向量模型可开启语义检索。没有向量模型时，仍可按关键词匹配已采纳手法、笔记和经历。

## 平台登录与访问

在配置页填写插件数据目录内的文件名，或填写下表的环境变量引用。凭据文件仅供运行账号读取，保存后重载插件。

| 来源 | 文件内容 | 环境变量引用 |
| --- | --- | --- |
| B 站 | JSON 对象，填写 sessdata，可选 bili_jct、buvid3、buvid4、dedeuserid | env:ASTRBOT_BILI_JSON |
| 贴吧 | JSON 对象，填写 BDUSS，可选 STOKEN | env:ASTRBOT_TIEBA_JSON |
| 知乎 | 一行 Access Secret，默认文件名 zhihu_access_secret | env:ASTRBOT_ZHIHU_SECRET |
| QQ | 直接使用 AstrBot 已连接的账号，有多个账号时选择平台实例并填写允许学习的群 | 无 |

## 采集与学习

- **B 站**。每行一个 BV 号或视频链接，链接可带分 P 参数。范围统一应用于这份列表。仅指定视频处理选中的分 P，全部按首次清单排队，追踪更新定期检查新增项。合集优先按视频清单展开，普通多分 P 视频按分 P 展开。
- **作者与主题**。填写 UID 后由选片模型筛选近期投稿，可持续追踪新增投稿。主题按关键词搜索。默认每 12 小时检查更新，每日最多解析 3 个视频或分 P，两次间隔 20 分钟。字幕可能要求登录。按时间和来源分析可用的字幕、弹幕和热评，随后筛选证据、提炼手法、生成例句、跨话题盲评并复核。无需下载视频。
- **养鱼刷B站联动**。开启接收精选后，兼容版本的养鱼刷B站完成选片时会把 BV 号交给本插件。解析、限额和去重与其他视频来源共用，原有浏览、推送和记忆任务照常运行。
- **贴吧**。内置采样按北京时间轮换名单。每轮在一个吧检查若干帖子，选取一段有明确回应关系的公开对话。提交前用临时代号代替作者，移除链接、提及和长数字。
- **知乎**。指定搜索主题。知识库留空使用本地资料库，选择 AstrBot 知识库后同步导入。
- **QQ**。指定群后记录对话反馈。只记录手法模式保留汇总反馈，联合盲评入库模式可将通过盲评的群内例句交给自学习插件。群聊链接解析可选用多平台内容解析插件。

## 记忆与自学习联动

默认检测 Self Learning 和 LivingMemory，可分别关闭。自学习处理表达审查与采纳，LivingMemory 保存通过审核的手法和已核实的公开经历。插件保留按人格隔离的检索索引和处理记录。单独安装时使用内置审核、语料和笔记。可设置本地笔记数、记忆重要度和梗百科联动。已回读的公开发言在本插件保留最近 30 天、最多 300 条。

## 插件联动

通过 context.get_registered_star("astrbot_plugin_today_learning") 取得已启用插件的 star_cls。调用 await star.public_context(persona, text, origin) 获取公开参考，作为临时引用交给当前人格。无匹配返回空字典。

发布端完成回读后，调用 await star.record_public_activity(persona, event)。event 包含 status（verified）、kind（ordinary、followup 或 topic）、tid、pid、title、body。仅传公开标题及已发表的原文。按人格和帖子、楼层编号去重。

## 与 Self Learning 一起使用

日常群聊和黑话学习由 Self Learning 负责。在「QQ 群反馈与自学习协作」中选择 QQ 平台实例和群号，开启反馈分析。机器人会关注群友引用自己回复的消息，以及同一位群友在 90 秒内紧接着说的话。引用最多回看一小时，普通群消息不会触发历史拉取。

- 只记录手法（默认）。正反馈通过盲评后，用接话手法调整倾向。明确的负反馈会让同一群里的这类手法暂时降权。通过盲评的群聊手法可以按所选人格汇总，群聊原句留在群内。
- 联合盲评入库。启用兼容的 Self Learning 后，将新编的例句提交到该群的风格库。
- 自研优先（默认）。匹配到合适的手法后，仅替换本轮可核实来源的群聊例句。保留其他插件的记忆、社交信息和黑话解释。未命中时继续使用原有例句。
- 自动协作。Self Learning 开启回复注入时，聊天只补充公开知识和已核实的经历。关闭注入时，多平台学习可以提供相关手法。今日贴吧独立使用公开素材。

实时反馈候选临时保存在内存，插件重载会清空未处理的候选。已评估记录保留在插件数据目录。


## 选择 B 站视频

打开插件功能页「B 站选集」，粘贴 BV 号或完整视频链接，点击解析清单。按集名勾选、全选、反选，或输入 1-4, 8, 10-12。保存只更新当前清单内的选择，保留其他来源。切换到「仅指定视频」会同时改变其他合集的追踪方式。保存后重新打开配置页查看，开启 B 站学习后按预算处理。

B 站采集使用在线视频的可用字幕、弹幕、热评及配图。私有字幕或受限内容可能需要登录。视觉模型可读封面和热评图片。按标题、UID、主题独立采集，也可以接收 [养鱼刷 B 站](https://github.com/momo-OwO-qwq/astrbot_plugin_bili_whale) 选中的视频。联动按版本检测，停用时释放本次运行的适配。

## 图片、表情与群聊

选择支持看图的模型，配置每次最多读取的图片数量与提示词。视觉说明只辅助理解，原话仍从文字材料核对。贴吧读取讨论配图，知乎只使用搜索结果提供的公开配图。QQ 群配图另行开启，限所选群内与机器人互动有关的反馈，图片会提交给视觉模型。

可选安装 [表情包管理器](https://github.com/anka-afk/astrbot_plugin_meme_manager)，开启自动收录后，在本插件分别启用联动和相应来源。公开候选交由管理器抽样、去重和判断。QQ 群沿用管理器原有采集。关闭联动后独立图片理解仍可用。

## 可选增强

| 插件 | 提供的能力 |
| --- | --- |
| [Self Learning](https://github.com/NickCharlie/astrbot_plugin_self_learning) | 风格样本审核与群聊协作 |
| [LivingMemory](https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory) | 按人格记忆和检索 |
| [Group Chat Plus](https://github.com/Him666233/astrbot_plugin_group_chat_plus) | 群聊决策与回复，本插件补充当前请求的相关语料 |
| [多平台解析](https://github.com/Qfxaile/astrbot_plugin_multi_parser) | 辅助解析群内分享 |
| [今日贴吧](https://github.com/rain306/astrbot_plugin_today_tieba) | 使用同人格公开知识和已采纳的手法，回传已确认的互动 |

在「功能联动」中查看连接状态。没有安装增强插件时，公开学习使用本地语料和笔记。选配 AstrBot 知识库和向量模型可用于资料检索。授权接口或账号不可用时，可分别停用该来源。


## 给大模型的安装提示词

复制下面这段给有服务器操作权限的助手。

> 请在当前 AstrBot 环境安装和调试「今日多平台学习」。从 https://github.com/rain306/astrbot_plugin_today_learning 获取最新稳定版，确认版本兼容后备份已有插件、配置与数据。通过插件管理器安装并核对加载状态。保留现有设置，不重复安装，不改动其他插件或 AstrBot 源码。保留已有清单，先用一条公开 BV 链接预览选集，不保存测试数据。核对平台授权、模型选择、盲评任务和每日预算，按我指定的来源配置定时学习。凭据只通过已配置的本地文件或环境变量读取，缺少时告诉我准确的文件名与字段。核对概览和联动状态，区分未安装、未启用及接口就绪。验收仅限只读操作，不对外发消息，不创建真实互动，不自动处理验证码。报告版本、检查结果、剩余配置和回滚路径。

## 运维

- 更新前备份插件目录、配置和同名数据目录。回滚时先停用插件，恢复匹配版本的代码与配置，再重载。互动台账和已处理记录应保留最新数据，避免重复处理。
- 若功能页未刷新，关闭并重新打开插件页面。排查时可提供 AstrBot 版本、插件版本和错误类型，移除账号信息、访问凭据和私人内容。
- 使用 [MIT 许可证](LICENSE)。B 站读取使用 [bilibili-api-python](https://github.com/Nemo2011/bilibili-api)，贴吧读取使用 [aiotieba](https://github.com/Starry-OvO/aiotieba)。
