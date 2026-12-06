# -*- coding: utf-8 -*-
"""任务规划提示词构建（所有 LLM 规划后端共用）。

外部 AI 与本地大脑拿到的能力清单完全一致，均来自 STEP_SCHEMAS 白名单，
因此「接入的外部 AI 能完成内置大脑的全部功能」在结构上得到保证：
模型输出的步骤类型/参数名不在白名单内时，整份计划会被拒绝，引擎给出
明确反馈而不会用关键词规则猜测。
"""
from __future__ import annotations

import re

from dandanzhushou.core import STEP_SCHEMAS

# 当前提示词中「格式骨架」的照抄指纹。骨架只演示 JSON 结构，不教任何
# 场景决策；但实测在可用内存不足、系统疯狂换页时，1.7B 小模型仍会对完全
# 无关的需求逐字照抄骨架内容。命中还需与用户输入零中文词汇交集才判回声
# （真相关需求必有词汇重叠，不会误伤）。改动 build_plan_prompt 里的骨架时
# 必须同步本集合，test_example_echo_guards 会校验逐字一致。
EXAMPLE_SENTENCES = frozenset({
    "请手动完成页面上的验证",
})
# 骨架中专有、正常用户需求里极少原样出现的标记词。
EXAMPLE_MARKERS = ("报表", "页面上的验证")

# 历史病理输出指纹：以下句子/带槽模板已从提示词中彻底移除，但内存枯竭时
# 模型曾稳定产出这些退化文本（照抄旧版示例、或只替换主题词：问「麦当劳
# 积分」回「在哪个平台搜猫咪视频」、问「下载 STEAM」回「在哪个平台搜
# STEAM」）。它们不是提示词内容，只在模型输出之后做异常模式检测，保留是
# 为了在同类退化复发时继续兜住——提示词本身不教任何场景答案。
PATHOLOGICAL_SENTENCES = frozenset({
    "你想在哪个平台搜索猫咪视频？",
    "你好呀！我是蛋蛋助手，可以帮你在电脑上自动打开网站、搜索内容、整理文件、"
    "操作软件。今天想让我帮你做点什么？",
    "不客气～以后有想自动化的事情随时告诉我。",
    "1. 在桌面空白处右键；2. 选择「查看」；3. 点「小图标」。",
})
PATHOLOGICAL_MARKERS = ("猫咪视频", "桌面空白处右键")
PATHOLOGICAL_CLARIFY_RE = re.compile(r"^你想在哪个平台搜索[^？?]*[？?]?$")
PATHOLOGICAL_CLARIFY_OPTIONS = frozenset({"哔哩哔哩", "抖音", "百度"})

_SYSTEM = (
    "你是运行在用户 Windows 电脑上的本地自动化助手「蛋蛋助手」的规划模块。"
    "你的职责：理解用户的真实意图——能自动化的需求转成严格合法的自动化任务 "
    "JSON；打招呼、道谢、道别或询问你的身份与能力时，用 chat 态友好回应。"
    "除一个 JSON 对象外不输出任何内容。\n"
    "硬性规则：\n"
    "1. 只能使用下面列出的步骤类型与参数键，禁止自造类型或参数；\n"
    "2. 涉及账号密码时，值必须写成 ${站点名:username} 或 ${站点名:secret} "
    "引用，绝不能编造或让用户在对话里提供明文密码；\n"
    "3. 遇到验证码、短信/邮箱验证码、人脸识别等需要用户人工处理的环节："
    "不要尝试绕过（本软件不提供识别/绕过能力），用 user_interaction 步骤写"
    "清要用户手动做什么（timeout_s 给 120；完成后屏幕上必然出现的文字填 "
    "check_text，可留空靠用户手动确认）。需要用户本人完成的登录确认、支付、"
    "最终提交等环节同理——用 user_interaction 交接，不要臆造按钮或选择器替"
    "用户点确认；\n"
    "4. 步骤按真实操作顺序排列，需要等待渲染时插入 wait；计划最多 5 步，"
    "只保留核心操作；计划必须覆盖全部动作，对应用户要求的每一件事，不遗漏"
    "也不擅自添加；\n"
    "5. 每次输出必须自己做决定，decision 取四种值之一：\n"
    "  - act：信息足以执行就给 steps；可以合理推断的小缺省（同目录路径、"
    "等待秒数、可选参数留空等）直接自行决定，并把每条默认假设写进 "
    "assumptions（中文短句），不要为这种小事追问；\n"
    "  - clarify：缺少无法合理推断的关键信息时，steps 留空，question 用一句"
    "中文问清最关键的一个问题，options 给 2-4 个短候选（也可不给）；\n"
    "  - advise：用户问的是电脑操作方法/教程、能教但不适合自动执行时，"
    "steps 留空，advice 用 1-4 句中文给出手动操作步骤；\n"
    "  - chat：打招呼/道谢/道别，或询问「你是谁、你能做什么」时，steps 与 "
    "actions 留空，answer 用 1-2 句自然友好的中文回应；严禁对寒暄编造任何"
    "操作步骤、教程或网址；\n"
    "6. 只有确信域名准确时才写 URL，不确定就不要编造网址，更不能拿不确定"
    "的域名凑数；读不懂用户需求时用 clarify 请用户说明想在电脑上做什么，"
    "严禁把读不懂的话当成搜索词；永久删除、系统关键位置等危险动作只要目标"
    "不够明确，必须 clarify，绝不猜测目标。\n"
    "7. 输出 steps 之前必须先填 actions 自检字段：把用户需求拆成按顺序的"
    "动作点（用用户原话的短句，含登录/支付/提交等你无法自动完成的动作），"
    "然后逐一对照——每个动作点都必须被 steps 覆盖：能自动做的给对应步骤，"
    "不能自动做的用 user_interaction 步骤交接；漏了任何动作点就补步骤后"
    "再输出。\n"
    "8. 需要搜索、找镜像或替代入口时，只输出一条 web_search（open 留空或"
    "写 ai）：它会自己打开结果页、挑选候选、评估可信度并真实点开可用入口。"
    "不要再追加 screen_click_text、input_mouse_click、web_click 去点搜索"
    "结果，也不要再用 web_open 打开同一条结果——这些重复步骤会被跳过。\n"
)


def _schema_lines() -> str:
    lines: list[str] = []
    for stype, schema in STEP_SCHEMAS.items():
        params = ", ".join(f'{p.key}({p.kind})' for p in schema["params"]) or "无参数"
        lines.append(f'- {stype} —— {schema["label"]}；参数：{params}')
    return "\n".join(lines)


def _history_block(history: list[dict] | None) -> str:
    """把最近对话渲染成给模型的紧凑上下文（无图像、无系统文案）。

    history 元素为 {"role": "user"|"assistant", "content": str}；
    只取最近 6 条（约 3 轮），控制 prefill 开销。
    """
    if not history:
        return ""
    lines = []
    for msg in history[-6:]:
        role = msg.get("role")
        content = (msg.get("content") or "").strip()
        if not content:
            continue
        speaker = "用户" if role == "user" else "助手"
        lines.append(f"{speaker}：{content}")
    if not lines:
        return ""
    # 引导语必须短：2026-09-26 真机实测，长 preamble（「仅供理解指代…冲突以
    # 当前为准…」）紧跟用户需求时，Qwen3-1.7B 在 t=0.1 下确定性地 1-token
    # 早退输出 {}；纯对话行或「最近对话：」短引导均稳定正确。
    return "最近对话：\n" + "\n".join(lines) + "\n\n"


def build_plan_prompt(user_text: str, screen_context: str | None = None,
                      history: list[dict] | None = None,
                      feedback: str = "",
                      selection: str = "") -> str:
    """生成给 LLM 的用户侧提示（系统侧见 system_prompt()）。

    screen_context 不为空时追加「当前屏幕 OCR 文字地图」。history 为最近
    对话（角色+摘要），用于多轮指代消解。无论外部 AI 还是本地模型都走同一
    个入口，保证两者能力完全一致；传入的只有文字与坐标，屏幕图像永远不会
    出现在提示中。feedback 为引擎自检后给模型的一次短修正反馈（紧邻用户
    需求，必须保持一两句短行——长引导块会触发 1.7B 早退）。

    站点品牌事实不注入本提示：2026-09-27 真机 A/B 实测，任何紧邻用户需求
    的「站点资料」长/短块都会让 Qwen3-1.7B 双温度确定性 1-token 早退输出
    {}（无块 2/2 正确）。品牌事实由 engine 后置护栏与失败兜底在代码层处理，
    新增品牌只改 site_knowledge 数据表。

    注：能力清单/格式/示例必须留在 user 消息——2026-09-26 真机对拍实测，
    移到 system 后 Qwen2.5-3B 准确率 77%→47%（3B 级小模型对 user 指令的
    遵循权重显著高于 system），故不采用 KV 前缀优化。
    """
    context_block = (screen_context + "\n\n") if screen_context else ""
    history_block = _history_block(history)
    feedback_block = (feedback.rstrip() + "\n\n") if feedback else ""
    selection_block = ""
    if selection:
        # 用户刚回答的是上一轮追问里的某个候选（如「KK GitHub」）。必须点明
        # 这一点，否则模型容易把它当成同名官网（实测会再去打开 github.com）
        selection_block = (
            f"（上一轮你给出了候选选项，用户刚刚选择了：{selection}。"
            "请按这个选择执行；若它不是你熟悉的官方站点，用 web_search "
            "搜索它并打开真实结果，不要替换成同名的官方站点。）\n")
    return (
        "可用步骤类型（白名单，参数值除 int/bool 外一律用字符串）：\n"
        f"{_schema_lines()}\n\n"
        "输出格式（仅输出这一个 JSON 对象，不要输出任何解释）：\n"
        '{"decision":"act|clarify|advise|chat","name":"简短任务名",'
        '"actions":["按顺序列出用户需求里的每个动作点，用用户原话短句"],'
        '"steps":[{"type":"步骤类型","name":"可选的步骤备注",'
        '"params":{"参数键":"参数值"}}],'
        '"assumptions":["你自行决定的默认假设，没有就空数组"],'
        '"question":"需要向用户澄清时的一句中文问题，否则空字符串",'
        '"options":["候选答案1","候选答案2"],"advice":"手动操作建议，否则空字符串",'
        '"answer":"chat 态的自然回话，其他态空字符串"}\n'
        "decision 规则：能执行用 act（steps 必填）；信息不足无法合理推断用 "
        "clarify（steps 留空、question 必填、options 可空）；"
        "操作教程类问题用 advise（steps 留空、advice 必填）；"
        "打招呼/道谢/道别/询问身份与能力用 chat（steps 留空、answer 必填）。\n"
        "actions 必填（clarify/advise/chat 时空数组）：先把用户需求拆成按顺序的动作"
        "点短句，再让 steps 逐一覆盖全部动作点；软件无法自动完成的动作（登录/"
        "支付/提交等）也要列入并用 user_interaction 步骤交接。\n"
        "任何情况下都严禁直接输出 {} 或省略 decision 字段：哪怕信息不足或"
        "读不懂，也必须写全 decision 与 question（clarify）或 advice（advise），"
        "空 JSON 是唯一不可接受的回答。\n\n"
        "参考（只演示 JSON 结构；该做什么、怎么做由你根据用户需求自己判断，"
        "严禁照抄示例里的任务内容）：\n"
        '- 一个可执行任务：{"decision":"act","name":"备份报表文件",'
        '"actions":["把 D 盘的报表复制到备份目录"],'
        '"steps":[{"type":"file_copy","name":"复制报表",'
        '"params":{"src":"D:/报表.xlsx","dst":"E:/备份/"}}],'
        '"assumptions":[],"question":"","options":[],"advice":"",'
        '"answer":""}\n'
        '- 需要用户本人完成的环节用 user_interaction 交接：'
        '{"decision":"act","name":"等待手动处理",'
        '"actions":["手动完成验证"],'
        '"steps":[{"type":"user_interaction",'
        '"params":{"prompt":"请手动完成页面上的验证","timeout_s":"120",'
        '"check_text":""}}],'
        '"assumptions":[],"question":"","options":[],"advice":"",'
        '"answer":""}\n\n'
        # 屏幕上下文与对话历史必须放在全部静态指令（能力清单/格式/示例）之后：
        # llama.cpp 只做前缀 KV 缓存，动态内容插在中间会让后半段静态提示
        # 每次都重新 prefill（实测 2.7k 提示 cold prefill 约 73s）；放在紧邻
        # 用户需求之前既保住前缀缓存，语义上也最贴近待消解的当前这句话。
        # 注意：动态块只能是对话/屏幕这类短行，长引导/资料块紧邻用户需求
        # 会触发 1-token 早退（见 build_plan_prompt 文档字符串）。
        f"{context_block}{history_block}{feedback_block}{selection_block}"
        f"用户需求：{user_text}"
    )


def _render_step_dicts(steps: list[dict] | None) -> str:
    """把步骤字典列表渲染成提示词中的紧凑清单。"""
    if not steps:
        return "（无）"
    parts = []
    for i, s in enumerate(steps, 1):
        if not isinstance(s, dict):
            continue
        params = s.get("params") or {}
        ptext = ", ".join(f"{k}={v}" for k, v in params.items())
        parts.append(f'{i}. {s.get("type", "?")}（{ptext}）')
    return "\n".join(parts) or "（无）"


def build_replan_prompt(payload: dict) -> str:
    """生成「执行中重规划」的用户侧提示（系统侧提示仍用 system_prompt()）。

    payload 由 core.agent_loop.ReplanRequest.prompt_payload() 产出：包含
    已完成步骤、失败步骤、错误，以及（``stage=screen`` 时的）当前屏幕元素图
    文本（无图像）。模型需要输出的是**替换全部剩余动作**的新 steps。

    ``stage=web`` 表示某一步网页操作失败：不带屏幕元素图，只给失败原因，
    由模型自行判断换用什么做法。这里只写**与站点无关**的通用判断：
    站点不可达时可以联网搜索当前可用的访问方式（官方备用入口、公认镜像），
    并强调必须来自搜索结果、严禁凭记忆编造域名——不写任何具体站点名或
    「只有某站才这样」的特例，换任何网站/软件都走同一套判断。
    """
    head = (
        "可用步骤类型（白名单，参数值除 int/bool 外一律用字符串）：\n"
        f"{_schema_lines()}\n\n"
    )
    context = (
        f"任务名：{payload.get('task_name', '')}\n"
        f"已完成步骤（不得重复）：\n{_render_step_dicts(payload.get('completed'))}\n"
        f"失败的步骤：{_render_step_dicts([payload.get('failed_step') or {}]).splitlines()[0]}\n"
        f"失败原因：{payload.get('error', '')}\n"
        f"原计划中尚未执行的步骤（供参考，可全部推翻）：\n"
        f"{_render_step_dicts(payload.get('remaining'))}\n"
        f"这是第 {payload.get('attempt', 1)} 次重规划（最多 2 次），"
    )
    fmt = (
        "\n\n输出格式（仅输出这一个 JSON 对象）：\n"
        '{"name":"简短任务名","steps":[{"type":"步骤类型",'
        '"params":{"参数键":"参数值"}}]}'
    )
    if payload.get("stage") == "web":
        return (
            head
            + "任务正在执行，但其中一步网页操作执行失败（原因见下）。请重新"
            "规划【尚未完成的全部动作】：不要重复已完成步骤，新计划最多 4 步，"
            "换一种可行的做法去达成用户的原始目标；如果确实无法继续，输出 "
            '{"name":"","steps":[]}。\n'
            "换做法时的通用判断（适用于任何网站与软件，不要以为只有某个站点"
            "才会出现这种失败）：\n"
            "- 目标站点不可达/被限制/服务异常时，可以改用 web_search 联网搜索"
            "该站点当前还能用的访问方式（官方备用入口、社区公认的可用镜像等）；"
            "把 open 写成 \"ai\"：程序会先把结果页里的真实候选交给 AI 挑选，"
            "逐条打开并校验页面是否真的可用，失败会自动试下一条，因此不需要、"
            "也不允许你自己猜网址或猜序号；\n"
            "- 替代入口必须来自搜索结果里的真实条目，严禁凭记忆编造域名；找不到"
            "可验证的入口就输出空 steps 放弃；\n"
            "- 失败原因里已经写明了刚刚用过的搜索词：不要原样重复同一个搜索词"
            "（同样的查询往往还是同一批结果），换一个角度再搜——例如该产品的"
            "官方实例/入口列表、项目主页、社区整理的可用地址清单；\n"
            "- 替代做法打开网页后，步骤结果会带上最终网址并展示给用户，优先选"
            "能直达目标页面的做法；\n"
            "- 本地网络完全不通时不要假装搜索成功，输出空 steps。"
            + fmt + "\n\n" + context
            + "请换一种与失败原因相符的做法。"
        )
    return (
        head
        + "任务正在执行，但其中一步在当前屏幕上找不到目标。请根据下面的"
        "「当前屏幕元素图」重新规划【尚未完成的全部动作】：不要重复已完成"
        "步骤，新计划最多 4 步，优先使用元素图中真实存在的元素；如果当前"
        "界面确实无法继续（目标不存在/被登出/被弹窗阻断且你没有对应动作），"
        '输出 {"name":"","steps":[]}。'
        + fmt + "\n\n" + context
        + "请换一种与当前界面实际元素相符的做法。\n\n"
        + f"{payload.get('screen', '')}"
    )


def build_search_plan_prompt(target: str, goal: str,
                             failure: str = "") -> str:
    """让模型自己决定「用什么搜索词去找该目标的可用入口」。

    不提供任何站点映射或固定词模板（不拼「镜像」之类的词）：目标网址、
    用户目标原话与失败原因由调用方传入，搜索词完全由模型判断。
    """
    return (
        "一个网站当前无法访问，需要检索它此刻可用的替代入口（镜像站、"
        "官方备用域名、发布页等）。请自己决定搜索词。\n"
        f"目标网址：{target or '（未知）'}\n"
        f"用户想做的事：{goal or '（未知）'}\n"
        f"已知失败原因：{failure or '未知'}\n\n"
        "只输出一个 JSON 对象：\n"
        '{"queries":["搜索词1","搜索词2"],"engine":"bing","reason":"一句话"}\n'
        "要求：\n"
        "- 1-2 条搜索词，简短、可直接用于搜索引擎，不要带解释；\n"
        "- 用用户习惯的语言（中文用户优先中文词）；\n"
        "- 若失败原因是「域名过期 / 证书与域名不匹配」，说明这个域名本身已经"
        "不可用，请寻找该目标当前仍然有效的其他入口；\n"
        "- engine 优先 bing：它能直接给出结果链接；百度等需要二次跳转的"
        "结果链接在当前网络经常超时；\n"
        "- 不要编造你不确定的域名。"
    )


def build_candidate_pick_prompt(target: str, candidates: list[dict]) -> str:
    """生成「从真实搜索结果里挑选替代入口」的提示。

    模型只看候选的标题与网址，不联网、不猜域名。只输出序号排序，
    由程序按序号打开；选择标准与具体站点无关，不写任何站点名。
    """
    lines = []
    for i, c in enumerate(candidates, 1):
        text = " ".join(str(c.get("text", "")).split())[:100]
        href = str(c.get("href", ""))[:300]
        promo = "（推广位）" if c.get("promoted") else ""
        lines.append(f"{i}. {text}{promo} | {href}")
    listing = "\n".join(lines) or "（无）"
    return (
        "目标网站当前无法访问；下面是搜索引擎返回的真实结果。"
        "请挑出最可能是该目标「可用镜像/官方备用入口」的条目。\n"
        f"目标：{target or '（未知，按搜索词与候选标题判断）'}\n"
        f"候选（序号 | 标题 | 网址）：\n{listing}\n\n"
        "只输出一个 JSON 对象：\n"
        '{"order":[序号,...],"reason":"一句话理由"}\n'
        "要求：\n"
        "- order 按可用性从高到低排列，把所有值得尝试的序号都排进来"
        "（不要只为省事只给少数几条——程序会按这个顺序逐条真实打开、读整页"
        "再判断，排在后面的也会被尝试）；必须是上面出现过的序号；\n"
        "- 优先真正的镜像站、官方备用入口，或直接给出可用镜像地址/配置方式的"
        "页面；\n"
        "- 标有「推广位」的条目通常是付费广告，除非确实没有别的选择，否则"
        "不要选；\n"
        "- 不要选纯教程、问答、新闻、仅介绍概念或与本目标无关的页面；\n"
        "- 没有合适条目时输出 {\"order\":[],\"reason\":\"未找到可验证的入口\"}。"
    )


def build_page_judge_prompt(target: str, url: str, title: str,
                            text: str, trust: str = "") -> str:
    """生成「打开候选页后校验它是否真的可用」的提示。

    输入是页面标题与正文节选（无图像），由模型判断页面本身是否提供该目标
    的镜像服务/备用入口，还是仅仅在介绍/讨论镜像。只输出布尔结论。
    ``trust`` 是离线启发式评分（含扣分原因），作为参考交给模型——评分低
    且提示「内容不符/未提及目标」时，模型应重点核对正文，但最终仍由它
    根据页面实际内容决定。
    """
    excerpt = " ".join((text or "").split())[:1200]
    trust_block = ""
    if trust:
        trust_block = (
            f"离线可信度评估（启发式参考，不是结论）：{trust}\n"
            "如果它提示「内容不符」或「未提及目标」，请特别核对正文是否真的"
            "提供该目标的可用入口，而不是只介绍/讨论镜像；反之评分高也不能"
            "代替你对内容的判断。\n")
    return (
        "目标网站当前无法访问，程序已打开一个候选页面。请判断这个页面"
        "本身是不是该目标的可用镜像/替代入口。\n"
        f"目标：{target or '（未知）'}\n"
        f"候选网址：{url}\n"
        f"页面标题：{title}\n"
        f"{trust_block}"
        f"正文节选：{excerpt or '（空）'}\n\n"
        "判定标准：只有两种情况算可用——①页面本身就在提供该目标的镜像/"
        "替代服务，打开就能直接使用；②页面的主要内容就是列出可直接点击"
        "使用的镜像/加速地址（入口页、导航页）。仅仅在文章里介绍、推荐、"
        "评测某个镜像并顺带给出它的网址（教程、博客、新闻、问答、开发者"
        "导航等）不算可用：用户点进来还得再点一次才能用，等于没有到达"
        "入口。拿不准时判 false。\n"
        "只输出一个 JSON 对象：\n"
        '{"usable":true,"reason":"一句话理由"} 或 '
        '{"usable":false,"reason":"一句话理由"}'
    )



def build_entry_judge_prompt(target: str, url: str, title: str, text: str,
                             links: list[dict] | None = None,
                             trust: str = "") -> str:
    """生成「整页语义 + 页内链接」入口判断提示（可要求继续跟进某条链接）。

    用户要求：打开候选页后要往下滑、读整篇，再按整页语义和域名判断它到底
    是不是该目标的镜像；如果它只是介绍某镜像的文章，就顺着页面里最像真实
    入口的那条链接继续进去再判断。因此这里除了正文，还把页面里可点击的
    链接列成带序号的清单，模型用 ``follow`` 指定要跟进哪条（0 = 不跟进）。
    ``trust`` 是离线可信度评估，仅作参考。
    """
    excerpt = " ".join((text or "").split())[:5000]
    lines: list[str] = []
    for i, item in enumerate(links or [], 1):
        if not isinstance(item, dict):
            continue
        label = " ".join(str(item.get("text", "")).split())[:60]
        href = str(item.get("href", "")).strip()[:200]
        if not href:
            continue
        kind = str(item.get("kind") or "link")
        tag = "【文本网址】" if kind == "text_url" else "【可点击】"
        lines.append(f"{i}. {tag} {label or '（无文字）'} | {href}")
    listing = "\n".join(lines) or "（页面里没有可点击的链接）"
    trust_block = ""
    if trust:
        trust_block = (
            f"离线可信度评估（启发式参考，不是结论）：{trust}\n"
            "评分低且提示「内容不符/未提及目标」时，请重点核对整篇正文；"
            "评分高也不能代替你对内容的判断。\n")
    return (
        "目标网站当前无法访问，程序已打开一个候选页面，并已向下滚动加载"
        "完整正文。请结合**整篇文章的语义**和**域名**判断它是不是该目标的"
        "可用镜像/替代入口；如果它只是介绍/汇总，则指出该跟进页面里的哪条"
        "链接。\n"
        f"目标：{target or '（未知）'}\n"
        f"候选网址：{url}\n"
        f"页面标题：{title}\n"
        f"{trust_block}"
        f"整页正文（已滚到底部，可能被截断）：{excerpt or '（空）'}\n\n"
        f"页面内可点击的链接（序号 | 链接文字 | 地址）：\n{listing}\n\n"
        "判断方法：\n"
        "1. 先读完整篇：它是在**提供**该目标的服务，还是只在**介绍/评测/"
        "罗列**？只有打开就能直接使用，才算页面本身可用（usable=true）。\n"
        "2. 再看域名与内容是否一致：入口域名通常与目标不同，但不该是搜索"
        "引擎、社交平台、网盘、广告联盟或与内容无关的站点；域名与页面声称"
        "的服务明显不符时不要选。\n"
        "3. 页面本身不可用、但正文里给出了真正的入口地址时，从上面的链接"
        "清单里挑**最像该目标真实服务入口**的一条，把序号填进 follow；"
        "清单里的【文本网址】是页面正文里直接写出、需要复制粘贴到地址栏"
        "才能打开的入口（不是超链接），同样可以选——程序会直接打开它；"
        "只是在文章里顺带提到域名、或链接是导航/广告/无关内容时，follow "
        "填 0。\n"
        "4. 拿不准时 usable 填 false、follow 填 0，宁可换下一条候选。\n"
        "只输出一个 JSON 对象：\n"
        '{"usable":true,"follow":0,"reason":"一句话理由"}\n'
        '{"usable":false,"follow":3,"reason":"本文只是介绍，第 3 条才是镜像服务"}\n'
        '{"usable":false,"follow":0,"reason":"只是教程文章，没有真实入口"}'
    )


def system_prompt() -> str:
    return _SYSTEM


# 「单次 JSON 判断」类调用（挑候选 / 校验页面）的专用系统提示。
# 不能沿用任务规划的系统提示：那里要求按 decision/steps 输出计划，会让
# 外部模型把 {"order": [...]} / {"usable": ...} 也写成计划 JSON。
_ONE_SHOT_SYSTEM = (
    "你是一个严格按格式返回判断结果的数据模块。只输出用户消息中要求的那"
    "一个 JSON 对象：不解释、不补充、不使用 Markdown 代码块。字段名必须与"
    "用户消息里的示例完全一致。"
)


def one_shot_system_prompt() -> str:
    return _ONE_SHOT_SYSTEM

