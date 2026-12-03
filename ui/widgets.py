"""可复用的小组件：表单行、进度四段、操作栏、日志区、单行输入对话框。"""

from __future__ import annotations

from PyQt6.QtCore import (QAbstractAnimation, QPointF, QRectF, Qt, QTimer,
                          pyqtSignal)
from PyQt6.QtGui import (QBrush, QColor, QFont, QFontMetrics, QPainter,
                         QPainterPath, QPen, QTextCharFormat, QTextCursor)
from PyQt6.QtWidgets import QHBoxLayout, QLayout, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import (
    Action,
    BodyLabel,
    CaptionLabel,
    CheckBox,
    FluentIcon,
    InfoBar,
    InfoBarIcon,
    InfoBarManager,
    InfoBarPosition,
    LineEdit,
    MessageBoxBase,
    PlainTextEdit,
    PrimaryPushButton,
    ProgressBar,
    PushButton,
    RoundMenu,
    SimpleCardWidget,
    SpinBox,
    SubtitleLabel,
    isDarkTheme,
    setCustomStyleSheet,
)

from gui_core import classify_log_line

from .theme import (
    BAR_HEIGHT,
    BAR_WIDTH,
    CARD_PADDING,
    COMPACT_CARD_PADDING,
    COMPACT_ROW_SPACING,
    COUNT_WIDTH,
    FIELD_SPACING,
    FOCUS_RING_COLOR,
    GAP,
    LABEL_WIDTH,
    LOG_MAX_LINES,
    NOTICE_BAR_W,
    NOTICE_BODY_GAP,
    NOTICE_BTN_H,
    NOTICE_CLOSE,
    NOTICE_CLOSE_MARGIN,
    NOTICE_ICON,
    NOTICE_ICON_GAP,
    NOTICE_PAD_B,
    NOTICE_PAD_L,
    NOTICE_PAD_R,
    NOTICE_PAD_T,
    NOTICE_RADIUS,
    NOTICE_TEXT_BTN_GAP,
    NOTICE_TITLE_GAP,
    PCT_WIDTH,
    ROW_SPACING,
    STAGES_WIDTH,
    interrupt_button_qss,
    log_color,
    log_font,
    notice_colors,
)

# 提示条字号：标题比正文大半号，与设计稿一致（14 / 13 px）
NOTICE_TITLE_FONT_PX = 14
NOTICE_BODY_FONT_PX = 13


class FocusCheckBox(CheckBox):
    """带焦点环的 Fluent 复选框。

    为什么需要这个类：qfluentwidgets 的 `CheckBox.paintEvent()` 只画「指示器 + 勾」，
    **完全没有 hasFocus 分支**，所以用 Tab 走到勾选框时屏幕上没有任何变化，用户不知道
    当前焦点在哪（实测确认）。这里在基类画完之后补一圈虚线焦点框。

    为什么用虚线圈而不是改填充色：勾选框的填充色已经承载了「勾选 / 未勾选」语义
    （勾选是主题色实心、未勾选是描边），再拿颜色表达焦点会让两者混淆。
    """

    def paintEvent(self, e) -> None:
        super().paintEvent(e)
        if not self.hasFocus():
            return
        painter = QPainter(self)
        painter.setRenderHints(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(FOCUS_RING_COLOR[1] if isDarkTheme() else FOCUS_RING_COLOR[0]))
        pen.setWidth(2)
        pen.setStyle(Qt.PenStyle.DashLine)  # 虚线，区别于「勾选态」的实线边框
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 4, 4)

    def focusInEvent(self, e) -> None:
        super().focusInEvent(e)
        self.update()

    def focusOutEvent(self, e) -> None:
        super().focusOutEvent(e)
        self.update()


class NoWheelSpinBox(SpinBox):
    """滚轮不改数值的数字输入框（避免悬停误触）。

    为什么需要这个类：qfluentwidgets 的 `SpinBox` 没有重写 `wheelEvent`，改值来自
    `QAbstractSpinBox` 的默认实现 —— 鼠标**悬停**在框上滚滚轮就会增减，连点进去都不
    用，很容易在滚动页面时误改数量上限。

    为什么只 `ignore()` 不 `accept()`：ignore 是「我不处理，交给父级」。将来若某处真
    套上了滚动区，滚轮在那里仍然能滚页面；没有滚动区时就是「什么都不发生」，而不是
    把事件吞掉让上层也收不到。

    键盘不受影响：聚焦后 ↑/↓（以及 PgUp/PgDn）仍可调值，无障碍路径保留。
    """

    def wheelEvent(self, event) -> None:
        event.ignore()


class SectionCard(SimpleCardWidget):
    """无标题卡片：省掉 `HeaderCardWidget` 那 48px 标题栏。

    分组靠卡片自身的圆角底色区分，标题空间让给内容 —— 窗口不高时首屏能直接
    看到全部导出参数，而不是大半藏在滚动区里。内容加到 `bodyLayout`。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setBorderRadius(6)
        self.bodyLayout = QVBoxLayout(self)
        self.bodyLayout.setContentsMargins(*CARD_PADDING)
        self.bodyLayout.setSpacing(ROW_SPACING)
        # 卡片最小尺寸 = 内容最小尺寸。少了这一条，卡片会被父布局压到比内容还矮，
        # 里面的行叠在一起（「拖小窗口把控件压得看不见」的直接来源）。
        self.bodyLayout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)

    def setCompact(self, compact: bool) -> None:
        """切紧凑密度：只收紧内边距与行距，为极小屏挤出几十像素。

        **不动字号与控件定宽** —— 那两样一改就会换行、反而更高，而且输入框里的
        长路径会被重新截断（见 `ui/theme.py` 的说明）。
        """
        self.bodyLayout.setContentsMargins(
            *(COMPACT_CARD_PADDING if compact else CARD_PADDING)
        )
        self.bodyLayout.setSpacing(
            COMPACT_ROW_SPACING if compact else ROW_SPACING
        )


class FormRow(QWidget):
    """一行表单：左侧定宽标签（右对齐）+ 右侧内容区。"""

    def __init__(self, label: str, parent=None):
        super().__init__(parent)
        self.hBoxLayout = QHBoxLayout(self)
        self.hBoxLayout.setContentsMargins(0, 0, 0, 0)
        self.hBoxLayout.setSpacing(FIELD_SPACING)

        self.label = CaptionLabel(label, self)
        self.label.setFixedWidth(LABEL_WIDTH)
        self.label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.hBoxLayout.addWidget(self.label)

        self.contentLayout = QHBoxLayout()
        self.contentLayout.setContentsMargins(0, 0, 0, 0)
        self.contentLayout.setSpacing(FIELD_SPACING)
        self.hBoxLayout.addLayout(self.contentLayout, 1)

    def add(self, widget: QWidget, stretch: int = 0) -> "FormRow":
        """把控件加到本行右侧内容区（返回自身，便于链式写法）。"""
        self.contentLayout.addWidget(widget, stretch)
        return self


class ElidedBodyLabel(BodyLabel):
    """不换行、超宽时画省略号的说明标签（专给进度行的说明列用）。

    为什么不能用普通 `BodyLabel`：它既不换行也不省略，给多宽就画多宽，**超出的部分
    直接被裁掉**；更糟的是它把「整段文字要多宽」也算进最小宽度 —— 导出时贴一条长
    任务说明，页面最小宽度会从 841 涨到 1261（实测），窗口比这窄时右侧一截（含所有
    按钮）会被窗口直接切掉。

    所以这里两件事一起做：
    1. `QSizePolicy(Ignored, Preferred)`：能伸展，但**不参与最小宽度**，长文本撑不大页面；
    2. 绘制时用 `elidedText` 补省略号，完整文本进 tooltip —— 至少看得出「还有更多」。

    为什么把 `setSizePolicy` 放在 `setText` 里：qfluentwidgets 的 `FluentLabelBase.__init__`
    是 `singledispatchmethod`，子类**不能重写 `__init__`**（会 `TypeError`），而父类构造期
    就会调一次 `setText`，正好赶上第一次设策略。
    """

    def setText(self, text: str) -> None:  # noqa: N802 - 重写 Qt 方法名
        self._full_text = text or ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setToolTip(self._full_text)
        super().setText(self._elided())

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        # 宽度一变省略位置就变；这里直接调父类 setText，避免回灌进自己的 setText 再算一遍
        BodyLabel.setText(self, self._elided())

    def _elided(self) -> str:
        text = getattr(self, "_full_text", "")
        if not text:
            return ""
        # 留 2px 余量，免得刚好卡在边界上时省略号压住最后一个字
        return self.fontMetrics().elidedText(
            text, Qt.TextElideMode.ElideRight, max(0, self.width() - 2)
        )


class ProgressPanel(QWidget):
    """进度四段：进度条 | 百分比 | 已完成阶段/总阶段 | 阶段内计数 | 说明文本。

    硬约束（Tk 版踩过）：进度条与三个计数列都**定宽**，只有最后的说明列吃
    stretch。否则说明文本一长一短就把进度条推来推去，导出时整条栏在跳。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.hBoxLayout = QHBoxLayout(self)
        self.hBoxLayout.setContentsMargins(0, 0, 0, 0)
        self.hBoxLayout.setSpacing(GAP)

        self.bar = ProgressBar(self)
        self.bar.setFixedWidth(BAR_WIDTH)
        # Fluent 的进度条默认只有 4px 高，200px 宽的横条太细，给到 8px 更好认
        self.bar.setFixedHeight(BAR_HEIGHT)
        self.bar.setRange(0, 100)
        self.bar.setValue(0)

        self.pct = BodyLabel("0%", self)
        self.pct.setFixedWidth(PCT_WIDTH)
        self.stages = BodyLabel("0/0", self)
        self.stages.setFixedWidth(STAGES_WIDTH)
        self.count = BodyLabel("0/0", self)
        self.count.setFixedWidth(COUNT_WIDTH)
        self.detail = ElidedBodyLabel("", self)

        for widget in (self.bar, self.pct, self.stages, self.count, self.detail):
            self.hBoxLayout.addWidget(widget)
        self.hBoxLayout.setStretchFactor(self.detail, 1)

    def apply_info(self, info: dict) -> None:
        """贴上 gui_core.parse_progress 的解析结果（四段口径唯一来源）。"""
        self.bar.setValue(int(info.get("overall") or 0))
        self.pct.setText(info.get("pct_text") or "0%")
        self.stages.setText(info.get("stages_text") or "0/0")
        self.count.setText(info.get("count_text") or "0/0")
        self.detail.setText(info.get("detail_text") or "")

    def reset(self) -> None:
        self.bar.setValue(0)
        self.pct.setText("0%")
        self.stages.setText("0/0")
        self.count.setText("0/0")
        self.detail.setText("")

    def set_starting(self) -> None:
        self.reset()
        self.detail.setText("启动…")

    def set_done(self) -> None:
        self.bar.setValue(100)
        self.pct.setText("100%")
        self.detail.setText("导出完成")

    def set_failed(self) -> None:
        # 失败时**故意不清零**：进度停在出错处，便于定位卡在哪一步
        self.detail.setText("失败（进度停在出错处）")

    def set_stopped(self) -> None:
        """用户中断：同样不清零，让人看见断在哪一步（下次重开是增量，不丢已下的资产）。"""
        self.detail.setText("已中断（进度停在中断处）")


class ActionBar(QWidget):
    """操作栏：中断 | 开始导出 | 检查全量 | 打开输出目录 | 进度四段。

    「中断」放在最左、默认禁用，导出或检查进行中才可点（见 set_running /
    set_checking）；文案随当前模式在「中断导出 / 中断检查」之间切换。
    「检查全量」是独立入口：它读现有镜像包、只写包里的 log/ 报告，不产出导出数据，
    因此与「开始导出」并列而不是塞进导出流程。

    样式用 setCustomStyleSheet 套深浅两套 QSS：一次性 setStyleSheet 会在主题切换时
    被样式管理器覆盖，按钮会退回 Fluent 默认的实心样式，与主按钮分不出层次。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.hBoxLayout = QHBoxLayout(self)
        self.hBoxLayout.setContentsMargins(0, 0, 0, 0)
        self.hBoxLayout.setSpacing(GAP)

        self.stop_btn = PushButton("中断导出", self)
        self.stop_btn.setEnabled(False)  # 仅导出/检查中可点
        self.stop_btn.setToolTip("中止本次导出并回到待机（不会从断点继续，下次重新导出）")
        setCustomStyleSheet(
            self.stop_btn,
            interrupt_button_qss(dark=False),
            interrupt_button_qss(dark=True),
        )

        self.run_btn = PrimaryPushButton("开始导出", self)
        self.check_btn = PushButton("检查全量", self)
        self.check_btn.setToolTip(
            "检查当前输出目录里的镜像是否完整：缺口、历史断链、未抓到的详情与图片。\n"
            "只读判定，不会补拉；报告写到包里 log/full-check.md"
        )
        self.open_btn = PushButton("打开输出目录", self)
        self.open_btn.setEnabled(False)
        self.progress = ProgressPanel(self)

        # 顺序即视觉顺序：中断在最左，两个主操作其次，最后是打开目录
        self.hBoxLayout.addWidget(self.stop_btn)
        self.hBoxLayout.addWidget(self.run_btn)
        self.hBoxLayout.addWidget(self.check_btn)
        self.hBoxLayout.addWidget(self.open_btn)
        self.hBoxLayout.addWidget(self.progress, 1)

    def set_running(self, running: bool) -> None:
        """把所有「导出中 / 空闲」的按钮状态收敛到一处。

        以前 run_btn 的文案与禁用散在 window.py 的 _start / _poll 三个分支里，加了
        中断按钮后状态组合变多，再散着写必然分叉。started=False 时中断按钮保持禁用：
        导出线程还没跑起来就点中断会被 export() 入口的 reset_cancel() 清掉。

        「检查全量」在导出期间必须禁用：两者都抢 `self.q` 与进度条，并发跑会互相
        覆盖状态（检查线程的终止信号会去恢复导出中的控件）。
        """
        self.run_btn.setEnabled(not running)
        self.run_btn.setText("导出中…" if running else "开始导出")
        self.check_btn.setEnabled(not running)
        # 中断按钮要等第一行进度到达才启用（见 set_interrupting 的注释），
        # 这里只在收尾时统一禁用
        self.stop_btn.setEnabled(False)
        self.stop_btn.setText("中断导出")

    def set_checking(self, running: bool) -> None:
        """检查模式的按钮状态（与导出**互斥**，不共用同一组如文案）。

        与 set_running 分开写而不是加参数：两者的「哪些控件该禁用」不同
        （检查不动参数控件、导出要锁参数），塞进一个函数迟早漏一个分支。
        """
        self.check_btn.setEnabled(not running)
        self.check_btn.setText("检查中…" if running else "检查全量")
        self.run_btn.setEnabled(not running)
        self.stop_btn.setEnabled(False)
        self.stop_btn.setText("中断检查")

    def set_interrupt_ready(self) -> None:
        """导出/检查真的跑起来了：允许中途打断。

        为什么不在 set_running(True) 里直接启用：export() 入口会调 reset_cancel()
        清掉过期请求，若在「线程已启动、reset 还没执行」这一瞬间点了中断，请求会被
        静默清掉、按钮却已经显示「可点」。等到第一条进度（或日志）到达再启用，
        既避开这个竞态，也天然排除了「还没开始就点」。

        检查模式同样走这条：fullcheck.run() 入口也调 reset_cancel()。
        """
        if self.run_btn.text() == "导出中…" or self.check_btn.text() == "检查中…":
            self.stop_btn.setEnabled(True)

    def set_interrupting(self) -> None:
        """已发出中断请求：禁用按钮防连点，等线程收尾后由 set_running(False) 复位。"""
        self.stop_btn.setEnabled(False)
        self.stop_btn.setText("中断中…")


class LogPanel(QWidget):
    """日志区：等宽、只读、自动滚到底、按语义着色、右键菜单、超过上限从头裁掉。

    着色只影响观感：级别由 `gui_core.classify_log_line` 判定，取不到颜色就跟随默认前景色。
    主题切换后调用 `refresh_colors()` 重新上色（已写进文档的日志不会自己变色）。

    右键菜单（复制全部 / 另存为文件 / 清空日志）只在这里弹，具体动作由控制器接线 ——
    面板不碰文件系统，方便单测。
    """

    copyRequested = pyqtSignal()
    saveRequested = pyqtSignal()
    clearRequested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.vBoxLayout = QVBoxLayout(self)
        self.vBoxLayout.setContentsMargins(0, 0, 0, 0)

        self.text = PlainTextEdit(self)
        self.text.setReadOnly(True)
        self.text.setFont(log_font())
        self.text.setPlaceholderText("导出日志会显示在这里（右键可复制 / 另存为 / 清空）")
        self.text.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.text.customContextMenuRequested.connect(self._show_menu)
        self.vBoxLayout.addWidget(self.text)

        # (起始位置, 结束位置, 级别)，主题切换时按这个表重刷颜色
        self._spans: list[tuple[int, int, str]] = []

    def _show_menu(self, pos) -> None:
        menu = RoundMenu(parent=self.text)

        copy_action = Action(FluentIcon.COPY, "复制全部", menu)
        copy_action.triggered.connect(self.copyRequested.emit)
        menu.addAction(copy_action)

        save_action = Action(FluentIcon.SAVE, "另存为文件…", menu)
        save_action.triggered.connect(self.saveRequested.emit)
        menu.addAction(save_action)

        menu.addSeparator()

        clear_action = Action(FluentIcon.DELETE, "清空日志", menu)
        clear_action.triggered.connect(self.clearRequested.emit)
        menu.addAction(clear_action)

        menu.exec(self.text.mapToGlobal(pos))

    def to_plain_text(self) -> str:
        return self.text.toPlainText()

    def append_line(self, line: str) -> None:
        level = classify_log_line(line)
        cursor = QTextCursor(self.text.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        # 必须先清掉字符格式：新插入的文本会**继承前一个字符的格式**，
        # 否则上一行的错误红会一路串到后面所有行（实测过）。
        cursor.setCharFormat(QTextCharFormat())
        start = cursor.position()
        cursor.insertText(line + "\n")
        end = cursor.position()
        self._spans.append((start, end, level))
        self._apply_span_color(start, end, level)
        self._trim()
        scrollbar = self.text.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def clear_log(self) -> None:
        self.text.clear()
        self._spans.clear()

    def line_count(self) -> int:
        return int(self.text.document().blockCount())

    def refresh_colors(self) -> None:
        """主题切换后重刷所有已写日志的颜色。"""
        for start, end, level in self._spans:
            self._apply_span_color(start, end, level)

    def _apply_span_color(self, start: int, end: int, level: str) -> None:
        """给 [start, end) 这一段上色。

        每一行都显式设色（含 info）：QTextDocument 里新插入的文本会继承前一个字符的
        字符格式，若普通行不上色，错误红会串到后面所有行；若用空格式重置又会变成纯黑，
        深色主题下看不见。所以颜色表里连 info 一起定义，插入与重刷都走这里。
        """
        color = log_color(level, isDarkTheme())
        if color is None:
            return
        cursor = QTextCursor(self.text.document())
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        fmt = QTextCharFormat()
        fmt.setForeground(color)
        cursor.mergeCharFormat(fmt)

    def _trim(self) -> None:
        """行数超限时从头部删掉 1000 行，避免长跑导出把内存和重绘拖垮。"""
        doc = self.text.document()
        if doc.blockCount() <= LOG_MAX_LINES:
            return
        # 记录被删掉的行，免得 _spans 越积越多、也免得重刷颜色时位置错位
        removed_lines = 1000
        cursor = QTextCursor(doc)
        cursor.movePosition(QTextCursor.MoveOperation.Start)
        cursor.movePosition(
            QTextCursor.MoveOperation.NextBlock,
            QTextCursor.MoveMode.KeepAnchor,
            removed_lines,
        )
        cut_pos = cursor.selectionEnd()
        cursor.removeSelectedText()

        kept = []
        for start, end, level in self._spans:
            if end <= cut_pos:
                continue  # 整行已被裁掉
            kept.append((max(start - cut_pos, 0), end - cut_pos, level))
        self._spans = kept


class WrappedInfoBar(InfoBar):
    """检查结果提示条：自绘卡片，位置/动画/关闭信号沿用 `InfoBar`。

    为什么要自己画：原版排版是「标题与正文并排（textLayout 给两者都设
    stretch=1）」，标题占掉左边一大块后正文只剩一百多像素，`漏了：Issue 评论。`
    会被硬折成两行；按钮又是贴顶端对齐的。折行算法本身也靠 `宽/10` 猜字符数，
    中英混排必然低估（这就是最初溢出的来源）。

    设计稿见 `.dsh-scratch/20261202-infobar-redesign/`，要点：
    - 中性底 + 左侧 3.5px 语义色条（方案 B），不再整块染色；
    - 标题独占一行，正文缩进对齐标题左沿，行距放宽；
    - 左侧图标与右侧「打开报告」**整卡纵向居中**；
    - 右上角独立关闭 ×（热区 22px，比原版 36×36 的小按钮轻）；
    - 卡片宽度跟着内容走，不撑满整行。

    继承 `InfoBar` 是为了白拿它的三样东西：`InfoBarManager` 的顶部定位与堆叠、
    滑入/淡出动画、`closedSignal` → manager.remove 的清理。**内部布局全部重排**，
    原来的 `titleLabel` / `contentLabel` / `iconWidget` / `closeButton` 不再使用。
    """

    _SIDE = 76          # 卡片左右留白（浮在父容器里，别贴边）

    def __init__(self, icon, title, content, orient=Qt.Orientation.Horizontal,
                 isClosable=True, duration=1000,
                 position=InfoBarPosition.TOP_RIGHT, parent=None):
        # 语义级别在交给父类之前就记下来：父类构造里会调一次 paintEvent 之外的
        # 东西（QSS / 布局），颜色得先准备好
        self._level = _icon_level(icon)
        self._raw_title = title or ""
        self._raw_body = content or ""
        super().__init__(icon, title, content, orient,
                         isClosable, duration, position, parent)

        # 原版那套控件全部收掉：本类自绘，不再用它们排版
        for w in (self.iconWidget, self.titleLabel, self.contentLabel,
                  self.closeButton):
            w.hide()
            w.setParent(None)
        self.textLayout.setContentsMargins(0, 0, 0, 0)
        self.textLayout.setSpacing(0)
        self.hBoxLayout.setContentsMargins(0, 0, 0, 0)
        self.hBoxLayout.setSpacing(0)
        self.widgetLayout.setContentsMargins(0, 0, 0, 0)
        self.widgetLayout.setSpacing(0)

        self._close_btn = NoticeCloseButton(self)
        self._close_btn.clicked.connect(self.close)
        self._close_btn.setVisible(bool(isClosable))

        self._action_buttons = []
        self._hover_close = False
        self._close_btn.installEventFilter(self)
        self.setMouseTracking(True)
        self._apply_shape()

    # ------------------------------------------------------------ 尺寸/定位

    def _adjustText(self) -> None:
        """覆盖父类「按字符数估宽 + `adjustSize()`」那条路径。

        父类在 `showEvent()` 里先调它、再交给 `InfoBarManager.add()` 定位。
        原实现只做 label 的 `TextWrap.wrap(chars=宽/9~10)` 然后 `adjustSize()`：
        对本类这种「控件全藏起来、整张卡片自绘」的实例，空布局的 sizeHint 是
        21×2，`adjustSize()` 会把卡片**从正常宽度收回到 21px**（实测 594 → 21），
        随后 manager 用这个 21px 宽度算居中位置（`x=(913-21)//2=446`），等卡片
        再撑回 594px 时右边就顶出窗口 127px —— 长文案右侧被裁、按钮点不到的根因。

        构造期父类也会调一次，那一刻 `_action_buttons` 还不存在，直接跳过。
        """
        if not hasattr(self, "_action_buttons"):
            return
        self._apply_shape()

    # ---------------------------------------------------------------- 测宽

    def _text_fonts(self):
        t = QFont(self.font())
        t.setPixelSize(NOTICE_TITLE_FONT_PX)
        t.setWeight(QFont.Weight.DemiBold)
        b = QFont(self.font())
        b.setPixelSize(NOTICE_BODY_FONT_PX)
        return t, b

    def _buttons_width(self) -> int:
        if not self._action_buttons:
            return 0
        total = sum(btn.sizeHint().width() for btn in self._action_buttons)
        total += 10 * (len(self._action_buttons) - 1)
        return total + NOTICE_TEXT_BTN_GAP

    def _chrome_width(self) -> int:
        close_w = (NOTICE_CLOSE + NOTICE_CLOSE_MARGIN) if self.isClosable else 0
        return (NOTICE_BAR_W + NOTICE_PAD_L + NOTICE_ICON + NOTICE_ICON_GAP
                + NOTICE_PAD_R + close_w + self._buttons_width())

    def _body_lines(self, avail: int) -> list:
        """按可用宽度把正文折行（逐段独立，保留原本的换行）。"""
        _, f_body = self._text_fonts()
        fm = QFontMetrics(f_body)
        if avail <= 0:
            return [self._raw_body]
        out = []
        for paragraph in self._raw_body.split("\n"):
            if not paragraph:
                out.append("")
                continue
            out.extend(_wrap_paragraph(paragraph, avail, fm))
        return out or [""]

    def _measure(self) -> tuple:
        """算卡片应有的宽高（初始与拖动都走这一条，不各自算一遍）。

        **尺寸必须显式算并 setFixedSize**：`QLabel(wordWrap)` 的 sizeHint 是
        「不折行的一整行」，让布局自己算会得到上千像素的宽度；而 `resize()`
        又会被随后的布局重算按 sizeHint 顶回去（实测同一父宽下初始 784、重算 696）。
        """
        f_title, f_body = self._text_fonts()
        fm_t, fm_b = QFontMetrics(f_title), QFontMetrics(f_body)
        parent = self.parent()
        limit = parent.width() if parent is not None else 900
        chrome = self._chrome_width()

        title_natural = fm_t.horizontalAdvance(self._raw_title)
        body_natural = 0
        for line in self._raw_body.split("\n"):
            body_natural = max(body_natural, fm_b.horizontalAdvance(line))

        # 内容自然宽；够窄就按内容，太宽就把正文折到父容器里放得下
        natural = chrome + max(title_natural, body_natural)
        card_w = min(natural, max(320, limit - self._SIDE))

        avail = card_w - chrome
        lines = self._body_lines(avail)
        body_h = len(lines) * fm_b.height() + (len(lines) - 1) * NOTICE_BODY_GAP
        title_h = fm_t.height() if self._raw_title else 0
        text_h = title_h + (NOTICE_TITLE_GAP if self._raw_title and lines else 0) + body_h

        card_h = max(NOTICE_PAD_T + text_h + NOTICE_PAD_B,
                     NOTICE_PAD_T + NOTICE_BTN_H + NOTICE_PAD_B,
                     62)
        # Qt 的 setFixedSize 只接受 int：NOTICE_BAR_W 是 3.5，参与运算后会得到
        # float，必须显式取整（否则 TypeError）
        return (int(round(card_w)), int(round(card_h)), lines,
                fm_t, fm_b, f_title, f_body)

    def _apply_shape(self) -> None:
        w, h, lines, fm_t, fm_b, f_t, f_b = self._measure()
        self._lines = lines
        self._fm_title = fm_t
        self._fm_body = fm_b
        self._font_title = f_t
        self._font_body = f_b
        self.setFixedSize(w, h)
        self._layout_children()
        # 宽度可能刚变过（初始 21 → 内容宽、或加了按钮），位置必须跟着重算
        self._reposition()

    def _reposition(self) -> None:
        """按**当前尺寸**向 manager 重新要一次落点。

        `InfoBarManager.add()` 只在 show 那一刻定位一次，之后除了父控件 Resize
        不会再动。而卡片宽度是「先 21px（show 时）、后 594px（挂上按钮后）」两段
        式长出来的，x 停在了按 21px 算的位置上。宽度一变就重算，才能保证居中。
        """
        parent = self.parent()
        if parent is None or not self.isVisible():
            return
        try:
            manager = InfoBarManager.make(self.position)
        except ValueError:
            return
        # 还没进 manager 的清单（构造期/手动 new 未 show）时 _pos 会 KeyError
        if self not in manager.infoBars.get(parent, []):
            return
        target = manager._pos(self)
        ani = self.property("slideAni")
        if isinstance(ani, QAbstractAnimation) and ani.state() == QAbstractAnimation.State.Running:
            # 滑入动画还没跑完：改终点，别硬 move（会和动画打架）
            ani.setEndValue(target)
        else:
            self.move(target)

    def _layout_children(self) -> None:
        """把关闭 × 与操作按钮摆到自绘坐标上（半宽/半高都是算出来的）。"""
        w, h = self.width(), self.height()
        if self.isClosable:
            # × 贴右上角：距右 = 内边距，距顶 = NOTICE_CLOSE_MARGIN
            self._close_btn.move(
                w - NOTICE_PAD_R - NOTICE_CLOSE,
                NOTICE_CLOSE_MARGIN,
            )
            self._close_btn.resize(NOTICE_CLOSE, NOTICE_CLOSE)

        # 操作按钮从右往左排，**让出 × 占的那一列**（否则按钮会压在 × 上）
        x = w - NOTICE_PAD_R
        if self.isClosable:
            x -= NOTICE_CLOSE + NOTICE_CLOSE_MARGIN
        for btn in reversed(self._action_buttons):
            bw, bh = btn.sizeHint().width(), NOTICE_BTN_H
            x -= bw
            btn.move(x, (h - bh) // 2)
            btn.resize(bw, bh)
            x -= 10

    # ---------------------------------------------------------------- 绘制

    def paintEvent(self, e):
        """整张卡片自绘：中性底 + 左色条 + 图标/标题/正文 + 关闭 ×。"""
        from PyQt6.QtWidgets import QStyleOption, QStyle

        opt = QStyleOption()
        opt.initFrom(self)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        # 先让 QFrame 画自己的底（透明），避免父类样式残留
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_Widget, opt, p, self)

        dark = isDarkTheme()
        c = notice_colors(dark)
        accent = log_color(self._level, dark) or QColor(c["body"])
        w, h = self.width(), self.height()

        # 卡片 + 边框
        rect = QRectF(0.5, 0.5, w - 1, h - 1)
        p.setPen(QPen(QColor(c["border"]), 1.0))
        p.setBrush(QBrush(QColor(c["card"])))
        p.drawRoundedRect(rect, NOTICE_RADIUS, NOTICE_RADIUS)

        # 左侧语义色条（裁在圆角内，避免方角毛刺）
        p.save()
        clip = QPainterPath()
        clip.addRoundedRect(rect, NOTICE_RADIUS, NOTICE_RADIUS)
        p.setClipPath(clip)
        p.fillRect(QRectF(0.5, 0.5, NOTICE_BAR_W, h - 1), accent)
        p.restore()

        # 图标：整卡纵向居中
        icon_cx = NOTICE_BAR_W + NOTICE_PAD_L + NOTICE_ICON / 2
        icon_cy = h / 2
        _draw_notice_icon(p, icon_cx, icon_cy, NOTICE_ICON, self._level, accent,
                          QColor(c["card"]))

        # 文字块整体纵向居中
        text_left = NOTICE_BAR_W + NOTICE_PAD_L + NOTICE_ICON + NOTICE_ICON_GAP
        title_h = self._fm_title.height() if self._raw_title else 0
        body_h = (len(self._lines) * self._fm_body.height()
                  + (len(self._lines) - 1) * NOTICE_BODY_GAP)
        gap = NOTICE_TITLE_GAP if self._raw_title else 0
        text_h = title_h + gap + body_h
        ty = (h - text_h) / 2

        if self._raw_title:
            p.setFont(self._font_title)
            p.setPen(QPen(QColor(c["title"])))
            p.drawText(QPointF(text_left, ty + self._fm_title.ascent()),
                       self._raw_title)

        p.setFont(self._font_body)
        p.setPen(QPen(QColor(c["body"])))
        by = ty + title_h + gap
        for i, line in enumerate(self._lines):
            p.drawText(QPointF(text_left,
                               by + self._fm_body.ascent()
                               + i * (self._fm_body.height() + NOTICE_BODY_GAP)),
                       line)

        # 关闭 ×
        if self.isClosable:
            g = self._close_btn.geometry()
            cx, cy = g.center().x(), g.center().y()
            if self._hover_close:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(QColor(c["close_hover"])))
                p.drawRoundedRect(QRectF(g), 4, 4)
            _draw_close_glyph(p, cx, cy, 9, QColor(c["close"]))

        p.end()

    def eventFilter(self, obj, e):
        """关闭 × 的悬停态自己管；父容器 Resize 走与初始相同的测量路径。"""
        from PyQt6.QtCore import QEvent

        if obj is getattr(self, "_close_btn", None):
            if e.type() == QEvent.Type.Enter:
                self._hover_close = True
                self.update()
            elif e.type() == QEvent.Type.Leave:
                self._hover_close = False
                self.update()
            return False
        if e.type() in (QEvent.Type.Resize, QEvent.Type.WindowStateChange):
            try:
                self.margin = self.margin          # 保持属性访问，便于调试
            except Exception:
                pass
        return super().eventFilter(obj, e)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._layout_children()

    # ---------------------------------------------------------------- 对外

    def addWidget(self, widget, stretch=0):
        """加操作按钮。**不用**父类实现：它往已废弃的 widgetLayout 里塞控件。

        改成自己托管，并在测宽后重排 —— 否则按钮加进来时卡片宽度还是旧的，
        按钮会压在文字上（这正是上一版「初始与拖动后不一致」的同类问题）。
        """
        widget.setParent(self)
        widget.show()
        self._action_buttons.append(widget)
        # 排到事件循环之后：此刻按钮还没 sizeHint（宽 0）
        QTimer.singleShot(0, self._apply_shape)

    @classmethod
    def new(cls, icon, title, content, orient=Qt.Orientation.Horizontal,
            isClosable=True, duration=1000,
            position=InfoBarPosition.TOP_RIGHT, parent=None):
        """必须覆盖 `new()`：原版这里写死 `InfoBar(...)` 而不是 `cls(...)`。"""
        bar = cls(icon, title, content, orient,
                  isClosable, duration, position, parent)
        bar.show()
        return bar


class NoticeBar:
    """顶部提示条的唯一入口：导出完成/失败/中断、日志提示、检查结果都走这里。

    统一前界面里有两种观感：qfluentwidgets 默认 `InfoBar`（整块语义色底、按
    「字符数」猜折行，长句在窄窗口里必然溢出）与自绘 `WrappedInfoBar`（中性底
    + 左侧语义色条、逐像素折行）。同一个窗口里两套样式，用户要求统一成方案 A，
    即：**所有顶部提示都长成同一张卡片**。

    约定（改这里前先读）：
    - 位置一律顶部居中（`InfoBarPosition.TOP`），逐条向下堆叠，不提供参数；
    - 文案固定「标题 + 正文」两句，正文可含换行（逐段保留）；
    - `duration=-1` = 常驻到用户手动关掉（失败、检查有漏这类必须看到的）；
    - 操作按钮在 `show()` **之前**建好并先量一次，卡片第一次定宽就含按钮，
      避免「先窄后宽、位置停在旧宽度」那条老问题。
    """

    _ICONS = {
        "success": InfoBarIcon.SUCCESS,
        "warn": InfoBarIcon.WARNING,
        "error": InfoBarIcon.ERROR,
        "info": InfoBarIcon.INFORMATION,
    }

    @classmethod
    def show(cls, level, title, content, parent=None, duration=6000,
             actions=(), is_closable=True) -> WrappedInfoBar:
        """弹一条提示，返回实例（需要手动 close 时用得上）。

        `actions` 是 `[(按钮文字, 槽函数), ...]`，按顺序从左到右排。
        """
        bar = WrappedInfoBar(cls._ICONS.get(level, InfoBarIcon.INFORMATION),
                             title, content, isClosable=is_closable,
                             duration=duration, position=InfoBarPosition.TOP,
                             parent=parent)
        for text, slot in actions:
            btn = PushButton(text, bar)
            if slot is not None:
                btn.clicked.connect(slot)
            bar.addWidget(btn)
        if actions:
            bar._apply_shape()
        bar.show()
        return bar

    @classmethod
    def success(cls, title: str, content: str, **kw) -> WrappedInfoBar:
        return cls.show("success", title, content, **kw)

    @classmethod
    def warning(cls, title: str, content: str, **kw) -> WrappedInfoBar:
        return cls.show("warn", title, content, **kw)

    @classmethod
    def error(cls, title: str, content: str, **kw) -> WrappedInfoBar:
        return cls.show("error", title, content, **kw)

    @classmethod
    def info(cls, title: str, content: str, **kw) -> WrappedInfoBar:
        return cls.show("info", title, content, **kw)


class NoticeCloseButton(QWidget):
    """提示条右上角的关闭热区（只负责点击与手型光标，图形在父类里画）。"""

    clicked = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("关闭")

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(e)


def _icon_level(icon) -> str:
    """从 InfoBarIcon 反查语义级别（决定色条与图标形状）。"""
    name = getattr(icon, "name", "")
    return {
        "WARNING": "warn",
        "SUCCESS": "success",
        "ERROR": "error",
        "INFORMATION": "info",
    }.get(name, "info")


def _draw_notice_icon(p, cx, cy, size, level, color, bg) -> None:
    """按语义画图标：警告=三角感叹号，成功=圆圈对勾，其余=圆圈 i。"""
    if level == "success":
        pen = QPen(QColor(color))
        pen.setWidthF(1.9)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        r = size / 2
        p.drawEllipse(QPointF(cx, cy), r - 0.5, r - 0.5)
        path = QPainterPath()
        path.moveTo(cx - r * 0.38, cy + r * 0.02)
        path.lineTo(cx - r * 0.08, cy + r * 0.32)
        path.lineTo(cx + r * 0.40, cy - r * 0.30)
        p.drawPath(path)
        return

    if level == "error":
        pen = QPen(QColor(color))
        pen.setWidthF(1.9)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        r = size / 2
        p.drawEllipse(QPointF(cx, cy), r - 0.5, r - 0.5)
        p.drawLine(QPointF(cx, cy - r * 0.42), QPointF(cx, cy + r * 0.10))
        p.drawPoint(QPointF(cx, cy + r * 0.45))
        return

    if level == "info":
        pen = QPen(QColor(color))
        pen.setWidthF(1.9)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        r = size / 2
        p.drawEllipse(QPointF(cx, cy), r - 0.5, r - 0.5)
        p.drawLine(QPointF(cx, cy - r * 0.44), QPointF(cx, cy - r * 0.10))
        p.drawLine(QPointF(cx, cy + r * 0.10), QPointF(cx, cy + r * 0.45))
        return

    # warn：圆角三角形 + 感叹号
    w = size * 1.06
    path = QPainterPath()
    path.moveTo(cx, cy - size / 2 - 0.5)
    path.lineTo(cx + w / 2, cy + size / 2 - 0.5)
    path.lineTo(cx - w / 2, cy + size / 2 - 0.5)
    path.closeSubpath()
    pen = QPen(QColor(color))
    pen.setWidthF(1.8)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(QBrush(QColor(color)))
    p.drawPath(path)

    f = QFont(p.font())
    f.setPixelSize(max(9, int(size * 0.62)))
    f.setWeight(QFont.Weight.Bold)
    p.setFont(f)
    p.setPen(QPen(bg))
    p.drawText(QRectF(cx - w / 2, cy - size / 2 - 1, w, size + 2),
               Qt.AlignmentFlag.AlignCenter, "!")


def _draw_close_glyph(p, cx, cy, size, color) -> None:
    pen = QPen(QColor(color))
    pen.setWidthF(1.5)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    h = size / 2
    p.drawLine(QPointF(cx - h, cy - h), QPointF(cx + h, cy + h))
    p.drawLine(QPointF(cx + h, cy - h), QPointF(cx - h, cy + h))


def _wrap_to_width(text: str, width: int, fm, keep_breaks: str = "") -> str:
    """按**真实像素宽度**把文本折成多行（保留原有的换行符）。

    用 `QFontMetrics.boundingRect` 逐段试排：这是 Qt 自己的排版结果，
    中英文混排、数字、全角括号都按实际字宽算，比「按字符数估算」准。
    纯数字/字母的长串（如 sha、参数名）也能在需要处断开。
    """
    if not text:
        return ""
    out = []
    for paragraph in text.split("\n"):
        if not paragraph:
            out.append("")
            continue
        out.extend(_wrap_paragraph(paragraph, width, fm))
    return "\n".join(out)


def _wrap_paragraph(text: str, width: int, fm) -> list:
    """把一段（无换行符）折成多行；按字符贪心，行首不留空格。"""
    lines = []
    current = ""
    for ch in text:
        candidate = current + ch
        if fm.horizontalAdvance(candidate) <= width or not current:
            current = candidate
        else:
            lines.append(current.rstrip())
            current = ch if ch != " " else ""
    if current:
        lines.append(current.rstrip())
    return lines or [""]


class TextInputDialog(MessageBoxBase):
    """带单行输入的 Fluent 对话框（「另存为…」「重命名」用）。"""

    def __init__(
        self,
        title: str,
        label: str = "",
        text: str = "",
        placeholder: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self.titleLabel = SubtitleLabel(title, self)
        self.hintLabel = CaptionLabel(label, self) if label else None

        self.lineEdit = LineEdit(self)
        self.lineEdit.setPlaceholderText(placeholder)
        self.lineEdit.setText(text)
        self.lineEdit.setClearButtonEnabled(True)

        self.viewLayout.addWidget(self.titleLabel)
        if self.hintLabel is not None:
            self.viewLayout.addWidget(self.hintLabel)
        self.viewLayout.addWidget(self.lineEdit)

        self.widget.setMinimumWidth(380)
        self.yesButton.setText("确定")
        self.cancelButton.setText("取消")
        self.lineEdit.setFocus()

    def value(self) -> str:
        return self.lineEdit.text().strip()
