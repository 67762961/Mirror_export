"""可复用的小组件：表单行、进度四段、操作栏、日志区、单行输入对话框。"""

from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen, QTextCharFormat, QTextCursor
from PyQt6.QtWidgets import QHBoxLayout, QLayout, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import (
    Action,
    BodyLabel,
    CaptionLabel,
    CheckBox,
    FluentIcon,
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
    PCT_WIDTH,
    ROW_SPACING,
    STAGES_WIDTH,
    interrupt_button_qss,
    log_color,
    log_font,
)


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
    """操作栏：中断导出 | 开始导出 | 打开输出目录 | 进度四段。

    「中断导出」放在「开始导出」左侧、默认禁用，只在导出中可点（见 set_running）。
    样式用 setCustomStyleSheet 套深浅两套 QSS：一次性 setStyleSheet 会在主题切换时
    被样式管理器覆盖，按钮会退回 Fluent 默认的实心样式，与主按钮分不出层次。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.hBoxLayout = QHBoxLayout(self)
        self.hBoxLayout.setContentsMargins(0, 0, 0, 0)
        self.hBoxLayout.setSpacing(GAP)

        self.stop_btn = PushButton("中断导出", self)
        self.stop_btn.setEnabled(False)  # 仅导出中可点
        self.stop_btn.setToolTip("中止本次导出并回到待机（不会从断点继续，下次重新导出）")
        setCustomStyleSheet(
            self.stop_btn,
            interrupt_button_qss(dark=False),
            interrupt_button_qss(dark=True),
        )

        self.run_btn = PrimaryPushButton("开始导出", self)
        self.open_btn = PushButton("打开输出目录", self)
        self.open_btn.setEnabled(False)
        self.progress = ProgressPanel(self)

        # 顺序即视觉顺序：中断在最左，主操作其次
        self.hBoxLayout.addWidget(self.stop_btn)
        self.hBoxLayout.addWidget(self.run_btn)
        self.hBoxLayout.addWidget(self.open_btn)
        self.hBoxLayout.addWidget(self.progress, 1)

    def set_running(self, running: bool) -> None:
        """把所有「导出中 / 空闲」的按钮状态收敛到一处。

        以前 run_btn 的文案与禁用散在 window.py 的 _start / _poll 三个分支里，加了
        中断按钮后状态组合变多，再散着写必然分叉。started=False 时中断按钮保持禁用：
        导出线程还没跑起来就点中断会被 export() 入口的 reset_cancel() 清掉。
        """
        self.run_btn.setEnabled(not running)
        self.run_btn.setText("导出中…" if running else "开始导出")
        # 中断按钮要等第一行进度到达才启用（见 set_interrupting 的注释），
        # 这里只在收尾时统一禁用
        self.stop_btn.setEnabled(False)
        self.stop_btn.setText("中断导出")

    def set_interrupt_ready(self) -> None:
        """导出真的跑起来了：允许中途打断。

        为什么不在 set_running(True) 里直接启用：export() 入口会调 reset_cancel()
        清掉过期请求，若在「线程已启动、reset 还没执行」这一瞬间点了中断，请求会被
        静默清掉、按钮却已经显示「可点」。等到第一条进度（或日志）到达再启用，
        既避开这个竞态，也天然排除了「还没开始就点」。
        """
        if self.run_btn.text() == "导出中…":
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
