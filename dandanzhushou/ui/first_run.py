# -*- coding: utf-8 -*-
"""首次启动流程：强制协议同意 + 交互式引导教程。"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel,
    QPushButton, QRadioButton, QScrollArea, QTextBrowser, QVBoxLayout, QWidget,
    QWizard, QWizardPage,
)

from dandanzhushou import AGREEMENT_VERSION, APP_NAME
from dandanzhushou.config import Settings

_LEGAL_DIR = Path(__file__).resolve().parent.parent / "legal"


# ---------------------------------------------------------------------------
# 1. 用户协议与隐私政策（强制同意）
# ---------------------------------------------------------------------------
class AgreementDialog(QDialog):
    """未勾选同意前「同意」按钮不可用；拒绝则退出应用。"""

    def __init__(self, settings: Settings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle(f"{APP_NAME} 用户协议与隐私政策")
        self.setMinimumSize(760, 600)
        layout = QVBoxLayout(self)

        tip = QLabel("欢迎使用蛋蛋助手。开始使用前，请仔细阅读以下协议与政策：")
        tip.setWordWrap(True)
        layout.addWidget(tip)

        self.browser = QTextBrowser()
        self.browser.setOpenExternalLinks(True)
        layout.addWidget(self.browser, 1)

        self.chk_agreement = QCheckBox("我已阅读并同意《蛋蛋助手 用户服务协议》")
        self.chk_privacy = QCheckBox("我已阅读并同意《蛋蛋助手 隐私政策》，并知悉个人信息的处理方式")
        self.chk_agreement.toggled.connect(self._refresh)
        self.chk_privacy.toggled.connect(self._refresh)
        layout.addWidget(self.chk_agreement)
        layout.addWidget(self.chk_privacy)

        btns = QDialogButtonBox()
        self.btn_accept = btns.addButton("同意并继续", QDialogButtonBox.ButtonRole.AcceptRole)
        self.btn_accept.setObjectName("primary")
        self.btn_decline = btns.addButton("不同意，退出", QDialogButtonBox.ButtonRole.RejectRole)
        self.btn_accept.setEnabled(False)
        self.btn_decline.setObjectName("danger")
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

        self.chk_agreement.toggled.connect(lambda: self._load_doc(self.chk_agreement.isChecked()))
        self._render_combined()

    def _render_combined(self) -> None:
        agreement = (_LEGAL_DIR / "agreement.md").read_text(encoding="utf-8")
        privacy = (_LEGAL_DIR / "privacy.md").read_text(encoding="utf-8")
        self.browser.setMarkdown(agreement + "\n\n---\n\n" + privacy)

    def _load_doc(self, _checked: bool) -> None:
        # 勾选时不需要重新加载；保留接口便于将来分栏展示
        self._refresh()

    def _refresh(self) -> None:
        self.btn_accept.setEnabled(
            self.chk_agreement.isChecked() and self.chk_privacy.isChecked())

    def accept(self) -> None:  # noqa: D401
        self.settings.agreement_accepted = True
        self.settings.agreement_version = AGREEMENT_VERSION
        self.settings.save()
        super().accept()


# ---------------------------------------------------------------------------
# 2. 交互式引导向导
# ---------------------------------------------------------------------------
class _TourPage(QWizardPage):
    """功能巡游页：标题走 QWizard 页眉，正文为「导语 + 分组要点」滚动区。

    sections 结构：[(分组标题 或 None, [要点 HTML 字符串, ...]), ...]
    要点用 QLabel 富文本渲染并自动换行，小屏幕下可滚动，保证 768p 可用。
    """

    def __init__(self, title: str, intro: str,
                 sections: list[tuple[str | None, list[str]]]) -> None:
        super().__init__()
        self.setTitle(title)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        host = QWidget()
        v = QVBoxLayout(host)
        v.setContentsMargins(6, 4, 10, 4)
        v.setSpacing(6)

        if intro:
            lead = QLabel(intro)
            lead.setWordWrap(True)
            lead.setObjectName("Caption")
            v.addWidget(lead)

        for head, items in sections:
            if head:
                tag = QLabel(head)
                f = tag.font()
                f.setBold(True)
                tag.setFont(f)
                v.addWidget(tag)
            for html in items:
                row = QLabel("• " + html)
                row.setWordWrap(True)
                row.setTextFormat(Qt.TextFormat.RichText)
                row.setContentsMargins(10, 1, 0, 1)
                v.addWidget(row)
        v.addStretch(1)
        scroll.setWidget(host)
        outer.addWidget(scroll)


def build_tour_pages() -> list[_TourPage]:
    """逐页介绍六个功能页与每个按钮；文案与界面实际按钮文案保持一致。"""
    pages: list[_TourPage] = []

    pages.append(_TourPage(
        f"欢迎使用 {APP_NAME}",
        "蛋蛋助手 是运行在您本机的自动化助手，说一句中文就能生成可编辑的任务计划，"
        "也可以用「积木」手动编排。本引导约 1 分钟，带您认识每一个页面与按钮；"
        "随时可以跳过，以后在「设置」里重新查看。",
        [
            (None, [
                "📁 <b>自动处理文件</b>：复制、移动、重命名、删除（默认进回收站）",
                "🌐 <b>自动操作网页</b>：打开网址、搜索、填表、截图、提取页面内容",
                "🖥 <b>自动操作电脑</b>：启动程序、等待、键鼠模拟等可组合步骤",
                "🤖 <b>AI 生成计划</b>：一句话生成多步任务，可执行、可保存、可再编辑",
                "🔒 <b>本地优先</b>：大脑模型离线运行，数据默认只保存在本机",
            ]),
        ],
    ))

    pages.append(_TourPage(
        "先认识主界面",
        "左侧是六个页面的导航，点图标或文字即可切换；窗口宽度小于 1060px 时，"
        "侧栏会自动收成只显示图标的窄条。",
        [
            ("左侧导航", [
                "💬 <b>AI 对话</b>：用一句话生成并执行自动化任务",
                "🧩 <b>任务</b>：用「积木」手动编排、管理自动化任务",
                "📊 <b>监控</b>：查看电脑资源占用、任务统计与告警",
                "🔐 <b>凭据库</b>：给「自动填表」步骤安全保存账号口令",
                "📋 <b>审计日志</b>：查看软件自身的每一步关键操作记录",
                "⚙️ <b>设置</b>：主题、角色、AI 引擎、自动化偏好、开放 API、数据管理",
            ]),
            ("其它位置", [
                "顶部显示当前页面名称，右上角常有该页的开关或状态徽标",
                "底部状态栏显示运行口号、版本号与数据目录的实际位置",
            ]),
        ],
    ))

    pages.append(_TourPage(
        "第 1 页：AI 对话 —— 一句话说出需求",
        "不确定怎么操作时，直接在这里写大白话，AI 会把需求拆成步骤再交给您确认。",
        [
            ("输入与发送", [
                "底部<b>输入框</b>：写需求；<b>Enter</b> 发送，<b>Shift+Enter</b> 换行",
                "蓝色<b>「发送」</b>按钮：发送消息；AI 思考时按钮变为「停止回答」",
                "欢迎语下的<b>三条建议</b>：点一下直接发送，不知道说什么时照着试",
            ]),
            ("AI 的四种回应", [
                "<b>给出计划</b>：气泡里列出每一步，确认后点 <b>「▶ 立即执行计划」</b>；"
                "暂时不跑就点 <b>「保存为任务」</b>，稍后到任务页运行",
                "<b>追问澄清</b>：信息不足时 AI 会提问，点击<b>候选答案</b>即可快速回复",
                "<b>教程建议</b>：适合您手动做的事，AI 会给出图文操作指引",
                "<b>合规拦截</b>：红色气泡表示请求违法或越权，已被直接拒绝",
            ]),
            ("顶部开关与状态", [
                "<b>AI 状态徽标</b>：显示当前用的是本地大脑、本地模型还是外部接口，以及是否在思考",
                "<b>「AI 总开关」</b>：临时不用 AI 可关闭，关闭后仍可手动编排任务；"
                "出现 <b>「去设置开启」</b> 按钮可一键跳到设置页",
            ]),
        ],
    ))

    pages.append(_TourPage(
        "第 2 页：任务 —— 积木式编排",
        "左侧是已保存的任务库，右侧是当前任务的编辑器，所有改动都会自动保存。",
        [
            ("左侧「任务库」", [
                "<b>➕ 新建</b>：创建一个空白任务",
                "<b>📥 导入</b>：从导出的 .json 备份文件恢复任务",
                "<b>📤 导出</b>：把当前任务另存为 .json 备份",
                "<b>🗑 删除</b>：删除选中的任务，删除前会要求确认",
            ]),
            ("右侧编辑区", [
                "<b>名称 / 说明</b>：改动后约 0.6 秒自动保存，新建任务会立即出现在左侧列表",
                "<b>步骤积木</b>：从中间列表把积木<b>拖</b>到右侧，或<b>双击 / 按回车</b>添加",
                "<b>执行步骤</b>：勾选框可临时启用/停用某一步；拖动可排序；"
                "<b>双击</b>编辑参数；<b>右键</b>复制或删除",
            ]),
            ("底部运行区", [
                "<b>▶ 运行</b>：依次执行步骤（一个步骤都没有时会提示先添加）",
                "<b>■ 停止</b>：执行过程中可立即中断",
                "<b>进度条</b>显示完成百分比，<b>执行日志</b>逐步记录成功、失败与跳过",
                "从 AI 对话点「立即执行计划」时，会自动跳到本页运行",
            ]),
        ],
    ))

    pages.append(_TourPage(
        "第 3 页：运行监控",
        "实时反映电脑状态和任务健康度，数据来自后台定时采样。",
        [
            ("指标卡与图表", [
                "<b>六张指标卡</b>：CPU 使用率、内存使用率（含占用 MB）、网络下行、网络上行、"
                "15 分钟任务统计（完成/失败）、当前告警数",
                "<b>两张折线图</b>：左侧 CPU / 内存，右侧网络上下行",
                "每张图右上角有 <b>5 分钟 / 1 小时 / 24 小时</b> 三个时间窗按钮",
                "横轴始终显示完整时间窗：软件刚打开、数据不足时曲线贴在右侧，随时间向左延展",
            ]),
            ("右侧按钮", [
                "<b>⚡ 立即采样</b>：不等定时周期，立刻补采一次数据",
                "<b>📄 生成今日报告</b>：生成最近 24 小时的 Markdown 性能报告并自动打开展示",
            ]),
            ("告警列表", [
                "CPU、内存持续超阈值等异常会自动记录；恢复正常后也会留下恢复记录",
                "一切正常时显示「暂无告警，系统运行正常」",
            ]),
        ],
    ))

    pages.append(_TourPage(
        "第 4 页：凭据库 —— 给自动填表用",
        "只有任务需要「自动填账号口令」时才用得到本页；不使用填表功能可保持为空。",
        [
            ("五个按钮", [
                "<b>➕ 新增凭据</b>：填写站点标识、用户名、口令、用途说明",
                "<b>编辑</b>（也可双击行）：修改已有凭据",
                "<b>删除</b>：删除前会弹出确认，显示站点名防止误删",
                "<b>📤 导出加密备份</b>：保存为 .dat 加密文件（非明文），换电脑时用于恢复（管理员）",
                "<b>⚠ 一键清除全部</b>：清空库内所有凭据（管理员，需确认）",
            ]),
            ("安全机制", [
                "列表中口令始终显示为 <b>●●●</b> 掩码，不会露出明文",
                "在任务参数里写 <b>${站点:username}</b>、<b>${站点:password}</b> 引用，"
                "执行时才自动填入，明文不会进入任务或日志",
                "底层采用 AES-256-GCM 加密，并通过 DPAPI 绑定本机 Windows 账户",
            ]),
        ],
    ))

    pages.append(_TourPage(
        "第 5 页：审计日志",
        "软件会把自己执行的关键操作如实记录，便于事后核对，日志内容刻意「少记」。",
        [
            (None, [
                "每条记录包含<b>事件类型、合规分类、时间</b>，最多保留最近 500 条",
                "<b>不记录</b>对话原文、凭据内容、文件完整路径等敏感信息",
                "<b>🔄 刷新</b>：重新读取最新记录",
                "<b>📤 导出日志</b>：把日志另存为文件，便于留存或反馈问题",
                "<b>清空日志</b>：仅管理员可用，执行前会二次确认",
            ]),
        ],
    ))

    pages.append(_TourPage(
        "第 6 页：设置（上）—— 外观、角色与偏好",
        "修改后记得点页面底部的「保存设置」，主题类改动保存后立即生效。",
        [
            ("外观与角色", [
                "<b>主题</b>：浅色 / 深色，保存后整个应用立即换肤",
                "<b>当前角色</b>：标准用户（默认）无法永久删除文件、导出凭据、清空数据；"
                "<b>管理员</b>拥有全部权限",
            ]),
            ("自动化偏好", [
                "<b>删除文件进回收站</b>：关闭后才允许永久删除（仅管理员）",
                "<b>屏幕识别（OCR）</b>：需单独开启，识别全程在本机完成，图片不上传",
                "<b>系统级键鼠模拟</b>：开启后如遇失控，把鼠标<b>猛甩到屏幕左上角</b>即可紧急中止",
                "<b>步骤间延时</b>：每步执行后的停顿秒数，给系统留出反应时间",
            ]),
        ],
    ))

    pages.append(_TourPage(
        "第 6 页：设置（下）—— 数据与法律",
        None,
        [
            ("数据管理", [
                "<b>打开数据目录</b>：在资源管理器中查看本机全部数据文件",
                "<b>一键清除全部</b>：删除全部凭据、任务与审计日志（管理员，需确认）",
            ]),
            ("法律文本", [
                "可随时回看<b>《用户服务协议》</b>与<b>《隐私政策》</b>",
                "页面底部的 <b>「🧭 重新查看新手引导」</b> 可随时再次打开本教程",
            ]),
        ],
    ))

    pages.append(_TourPage(
        "安全机制与个人信息保护",
        "蛋蛋助手 遵循「最小必要、本地优先」原则，以下机制在每一次操作中都生效。",
        [
            (None, [
                "AI 模型在本机运行，屏幕识别也在本机完成，图像绝不上传",
                "对话与任务数据默认只保存在本机，不主动外发",
                "违法请求识别在内置规划层拦截，<b>无法通过外部模型绕过</b>；日志不记录原文",
                "<b>双角色最小权限</b>：永久删除、清空数据、凭据导出仅限管理员",
                "危险操作均有<b>二次确认</b>，删除文件默认进回收站",
                "可随时在「设置 → 数据管理」<b>一键清除全部个人信息</b>",
            ]),
        ],
    ))

    return pages


class _ThemeAIPage(QWizardPage):
    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self.settings = settings
        self.setTitle("个性化选择")
        layout = QVBoxLayout(self)

        layout.addWidget(QLabel("选择主题（可随时在设置中切换）："))
        row = QHBoxLayout()
        self.rb_light = QRadioButton("☀ 浅色")
        self.rb_dark = QRadioButton("🌙 深色")
        (self.rb_dark if settings.theme == "dark" else self.rb_light).setChecked(True)
        self.group = QButtonGroup(self)
        for rb in (self.rb_light, self.rb_dark):
            self.group.addButton(rb)
            row.addWidget(rb)
        row.addStretch(1)
        layout.addLayout(row)

        layout.addSpacing(12)
        self.chk_ai = QCheckBox("启用 AI 自然语言功能（可随时关闭，关闭后不影响手动编排）")
        self.chk_ai.setChecked(settings.ai_enabled)
        layout.addWidget(self.chk_ai)
        hint = QLabel("AI 使用本机已配置的模型离线理解自然语言，对话内容不会因模型"
                      "离开电脑；关闭本项不影响在「任务」页手动编排流程。")
        hint.setWordWrap(True)
        hint.setObjectName("Caption")
        layout.addWidget(hint)
        layout.addStretch(1)

    def commit(self) -> None:
        self.settings.theme = "dark" if self.rb_dark.isChecked() else "light"
        self.settings.ai_enabled = self.chk_ai.isChecked()


class _ReadyPage(QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("一切就绪")
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(
            "引导到此结束，建议从「AI 对话」开始，试着输入：\n\n"
            "    打开 https://example.com 并截图\n\n"
            "也可以在「任务」页通过拖拽积木手动编排流程。\n"
            "随时可以在「设置」页底部点击「🧭 重新查看新手引导」再次查看本教程。"))


class OnboardingWizard(QWizard):
    """新手引导向导。

    首次启动（first_run=True）：末尾附「个性化选择」页，完成后提交主题/AI
    选择并写入 onboarding_done；提供「跳过引导」按钮直接接受默认设置。
    从设置页再次查看（first_run=False）：只走功能巡游，不改动任何设置，
    「取消」仅关闭窗口。
    """

    def __init__(self, settings: Settings, first_run: bool = True,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self._first_run = first_run
        self.setWindowTitle("蛋蛋助手 新手引导")
        self.setWizardStyle(QWizard.WizardStyle.ModernStyle)
        self.setMinimumSize(720, 540)
        self.resize(780, 620)

        for page in build_tour_pages():
            self.addPage(page)

        self.theme_page: _ThemeAIPage | None = None
        if first_run:
            self.theme_page = _ThemeAIPage(settings)
            self.addPage(self.theme_page)
        self.addPage(_ReadyPage())

        if first_run:
            # 自定义按钮放在「上一步」左侧；跳过 = 接受默认选择，不强制看完。
            self.setOption(QWizard.WizardOption.HaveCustomButton1, True)
            self.button(QWizard.WizardButton.CustomButton1).clicked.connect(self.accept)
        # 每次翻页 QWizard 都可能重新 polish 按钮，把文案还原成英文。
        self.currentIdChanged.connect(lambda _id: QTimer.singleShot(0, self._retranslate))

    def _retranslate(self) -> None:
        """统一设置按钮中文文案（show / 翻页 / 语言变更后调用）。"""
        self.button(QWizard.WizardButton.FinishButton).setText(
            "开始使用" if self._first_run else "看完了")
        self.button(QWizard.WizardButton.NextButton).setText("下一步")
        self.button(QWizard.WizardButton.BackButton).setText("上一步")
        self.button(QWizard.WizardButton.CancelButton).setText(
            "取消并退出" if self._first_run else "关闭")
        if self._first_run:
            self.button(QWizard.WizardButton.CustomButton1).setText("跳过引导")

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        # QWizard 在首次 polish 时会用系统语言重写按钮文案，构造函数里设置的
        # 中文会被还原成 Back/Next/Cancel，必须在 show 之后重新设置。
        QTimer.singleShot(0, self._retranslate)

    def changeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self._retranslate()

    def accept(self) -> None:  # noqa: D401
        if self._first_run:
            assert self.theme_page is not None
            self.theme_page.commit()
            self.settings.onboarding_done = True
            self.settings.save()
        super().accept()
