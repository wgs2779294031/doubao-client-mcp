"""离线任务建议。只看本次参数，不读菜单、附件或历史，也不决定执行权限。"""
import re


INTENTS = ("auto", "chat", "reasoning", "code", "web", "research", "files",
           "cloud", "image", "video", "panel")

_REASONS = {
    "chat": "普通对话或文字任务",
    "fast": "简答、翻译或简短改写",
    "reasoning": "需要推导、论证或逐步分析",
    "code": "涉及编程、调试或代码审查",
    "files": "需要结合附件内容回答",
    "web": "需要联网查找或核对资料",
    "research": "需要多路调研并比对来源",
    "panel": "需要多个模型分别回答或评审",
    "cloud": "要求在云电脑中执行任务",
    "image": "要求生成图片",
    "video": "要求生成视频",
    "explicit": "按指定的任务类型规划",
}

# 先按分句区分“不要生成视频，请画一张图”。下面的规则仅用于推荐，
# 不把否定词识别或关键词匹配当作授权。涉及操作的意图要求动作和对象同时出现。
_NEGATIVE = (r"不(?:要|用|必|需要|许|能|想|联网|上网|生成|制作)|无需|禁止|请勿|(?:^|请)别|"
             r"\b(?:never|avoid|without|no|not|don['’]t)\b")
_TOPIC = (r"如何|怎么|怎样|教程|什么是|为什么|有什么区别|原理|多少钱|收费|可行吗|翻译|译成|译为|"
          r"^(?:请|帮我|给我|我想)?(?:介绍|解释|了解|教我|谈谈|翻译)|云(?:电脑|桌面)(?:能|可以|是否)|"
          r"\b(?:how (?:do|can|to|would)|what is|explain|tutorial|why|translate|can (?:a )?cloud)\b")
_WRITING = (r"文案|分镜|脚本|台词|提示词|口播|标题|故事板|大纲|教程|方案|视频分析|"
            r"\b(?:script|prompt|caption|storyboard|outline|tutorial|idea)s?\b")
_CREATE = r"(?:生成|创作|制作|做|设计|绘制|(?<!动)画|\b(?:generate|make|create|draw|design)\b)"
_IMAGE = r"图片|图像|插画|海报|照片|壁纸|头像|封面|张图|幅画|\b(?:image|photo|picture|poster|illustration|portrait)s?\b"
_VIDEO = r"视频(?!封面)|短片|动画|\b(?:video|animation|short film|clip)s?\b"
_MEDIA = re.compile(_CREATE + r".{0,40}?(?:(?P<image>" + _IMAGE + ")|(?P<video>" + _VIDEO + "))")
_CLOUD = r"(?:云电脑|云桌面|\bcloud (?:computer|desktop|pc)\b)"
_ACTION = r"(?:运行|执行|跑|安装|部署|打开|处理|生成|合并|转换|\b(?:run|execute|install|deploy|open|process|build)\b)"
_PANEL = (r"(?<!\d)(多|两|[二三四五六七八九十]+|[2-9]|[1-9]\d+)(?:个|位|种|款|家)?模型|"
          r"\b(multiple|two|three|four|five|several|[2-9]|[1-9]\d+) models\b")
_NUMBERS = dict(zip("两二三四五六七八九十", (2, 2, 3, 4, 5, 6, 7, 8, 9, 10)))
_NUMBERS.update(two=2, three=3, four=4, five=5)
_RESEARCH = (r"深度(?:调研|研究)|交叉(?:查证|核实|核对)|交叉验证.{0,8}(?:来源|出处|资料)|"
             r"多(?:来源|源|路|方)(?:调研|检索|核实|查证)|"
             r"\b(?:deep research|cross[ -]?check|independent sources|multiple sources)\b")
_WEB = (r"联网|上网|搜一下|搜一搜|查资料|查证|检索|调研|核实来源|(?:查|搜|找).{0,12}(?:最新|官网|新闻|资料|来源|天气)|"
        r"(?:最新|今天|今日|实时).{0,12}(?:消息|新闻|行情|动态|公告|价格|天气|汇率)|"
        r"\b(?:search (?:the )?(?:web|internet|online)|look up|browse (?:the )?web|fact[ -]?check|research)\b")
_FILES = (r"(?:阅读|分析|总结|查看|根据|解读|提取|读取|概括|检查|检索|比对|参考|执行|运行|处理|转换|使用|打开|翻译|基于|结合).{0,8}(?:附件|上传的文件)|"
          r"(?:附件|上传的文件)(?:中|里|内|所含|内容)|(?:整理|分析|汇总).{0,5}(?:这批|大量|上传的)(?:文件|文档|资料|pdf)|"
          r"\b(?:attached (?:file|document|pdf)|the attachment)\b")
_CODE = (r"写.{0,8}(?:代码|程序|函数)|写(?:一?个)?(?:爬虫|自动化)?脚本|编程|调试|修复报错|代码审查|重构|单元测试|"
         r"\b(?:python|javascript|typescript|sql|bash|powershell|debug|refactor|code|coding|unit tests?)\b")
_REASONING = r"推理|推导|论证|证明|解题|逐步分析|数学题|\b(?:prove|derive|reasoning|step by step|solve)\b"
_FAST = r"快速回答|简短|一句话|简要|翻译|译成|润色|你好|你是谁|\b(?:briefly|translate|quick answer|hello|hi)\b"


def _infer(question, has_files, models):
    parts = [p.strip() for p in re.split(r"[，,。！？!?；;\n]", question.lower())]
    active = [p for p in parts if p and not re.search(_NEGATIVE, p)]
    actions = [p for p in active if not re.search(_TOPIC, p)]

    def matches(pattern, clauses=actions):
        return any(re.search(pattern, part, re.ASCII) for part in clauses)

    offline = matches(r"(?:" + _NEGATIVE + r").{0,12}(?:联网|上网|\bweb\b)|不联网|不上网|\boffline\b", parts)
    files = has_files or matches(_FILES, active)
    # “检索附件中的调研资料”只需阅读附件。有明确联网要求时仍保留联网建议。
    search = not offline and (not files or matches(r"联网|上网|网上|官网|\b(?:web|internet|online)\b", active))
    # Keep independent signals. Selecting one workflow must not drop an
    # additional web request, file dependency or creation operation.
    research = search and matches(_RESEARCH)
    web = search and (matches(_WEB) or matches(r"^(?:请|帮我)?(?:联网|上网)(?:查|搜|检索)", active))
    count = None
    for part in actions:
        match = re.search(_PANEL, part)
        if match and re.search(r"回答|评审|评估|讨论|审查|打分|对照|给出|联网|检索|查证|"
                               r"\b(?:answer|review|evaluate|critique|debate|search)\b", part):
            word = match.group(1) or match.group(2)
            if word in ("多", "multiple", "several"):
                count = 0
            elif word.isdecimal() and len(word) < 5:
                count = int(word)
            else:
                count = _NUMBERS.get(word, -1)
            break
    panel = models or count is not None or matches(r"(?:重大|重要)决策(?:分析|评估|评审)|多模型(?:独立)?对比")
    requested = []
    if research or (web and panel):
        requested.append("research")
    elif panel:
        requested.append("panel")
    elif web:
        requested.append("web")
    if matches(_CLOUD + ".{0,24}" + _ACTION + "|" + _ACTION + ".{0,40}" + _CLOUD):
        requested.append("cloud")
    for part in actions:
        if re.search(_WRITING, part) or re.search(_CODE, part, re.ASCII):
            continue
        media = list(_MEDIA.finditer(part))
        if media:
            requested.extend(m.lastgroup for m in media)
            if re.search(r"(?:图片|图像|海报)(?:和|及|与|、)视频|视频(?:和|及|与|、)(?:图片|图像|海报)", part):
                requested.extend(("image", "video"))
        elif re.search(r"生成一?[张幅].{0,20}的图|(?:画|绘制)(?:图|一?[张幅个只条朵座])|\bdraw (?:a|an|me)\b", part):
            requested.append("image")
    if not requested:
        requested.append("files" if files else "code" if matches(_CODE, active) else
                         "reasoning" if matches(_REASONING, active) else "chat")
    targets = list(dict.fromkeys(requested))
    return targets[0], targets[1:], files, count or None


def plan(question, *, intent="auto", has_files=False, model=None, strategy=None,
         models=None, synthesize=True):
    """返回可序列化建议，保留显式选择。调用层负责参数冲突、预算和授权校验。"""
    if intent not in INTENTS:
        raise ValueError("未知任务类型")
    if intent == "auto":
        target, extra, files, count = _infer(question, has_files, models)
    else:
        target, extra, files, count = intent, [], intent == "files" or has_files, None
    review = target in ("panel", "research")
    cloud = target == "cloud"
    skill = {"image": "图片生成", "video": "视频生成"}.get(target)
    tool = {"panel": "doubao_panel", "research": "doubao_research",
            "cloud": "doubao_cloud_run"}.get(target, "doubao_ask")
    fast = target == "chat" and re.search(_FAST, question, re.I)
    if strategy is None and model is None:
        strategy = {"chat": "fast" if fast else "balanced", "reasoning": "reasoning",
                    "files": "reasoning", "code": "code", "web": "research"}.get(target)
    reason = "explicit" if intent != "auto" else ("fast" if fast else target)
    participants = len(models) if models else (count if count and count > 0 else 2)
    return dict(intent=target, additional_intents=extra, requires_files=files,
                requested_models=count if count != -1 else None, unclear_model_count=count == -1,
                tool=tool, mode="work" if cloud else "chat",
                env="cloud" if cloud else None, skill=skill,
                web_search=True if target in ("web", "research") else None,
                model=model, strategy=strategy,
                estimated_calls=participants + int(synthesize) if review else 1,
                reason_code=reason, reason=_REASONS[reason])
