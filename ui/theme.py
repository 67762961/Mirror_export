"""界面设计令牌：间距、字号、定宽、日志参数。

颜色不在这里堆：品牌色由 `ui.theme_manager` 通过 `setThemeColor` 设置，
深浅色由 qfluentwidgets 的主题系统统一驱动；这里只放布局数值与等宽字体族，
避免同一类数值散落在各个控件里（改一处要满文件找）。
"""

from __future__ import annotations

from PyQt6.QtGui import QFont

# 页面与卡片（整体偏紧凑：去掉卡片标题栏后，首屏要能直接看到全部参数）
PAGE_MARGIN = (24, 10, 24, 12)   # 内容区外边距（上边留给标题栏）
CARD_PADDING = (16, 12, 16, 12)  # 卡片内边距
CARD_SPACING = 10                # 卡片之间的垂直间距
ROW_SPACING = 8                  # 卡片内各行之间
LABEL_WIDTH = 72                 # 表单左侧标签列宽（各行对齐）
FIELD_SPACING = 8                # 同一行内控件之间

# 控件最小尺寸：窗口被拖到最小时的下限（高度不用管，Fluent 控件都是定高 33）
FIELD_MIN_WIDTH = 240            # 单行输入框（owner/repo 这类长路径要能看到开头）
SPIN_WIDTH = 134                 # 数量上限输入框：上下按钮各 31px + 边距之后，文本框剩 42px，
                                 # 刚好放下 5 位数 "10000"（需 40px）；116 时只剩 24px，会把
                                 # 10000 裁成 "100C"。不直接取 sizeHint(138) 是为了让「数量上限」
                                 # 那一行的最小宽度留在 880 窗口下限之内。
BTN_MIN_WIDTH = 76               # 组合管理那排按钮

# 「选项」行 5 个勾选框之间的间距。原先是行内写死的 18px；加到 5 个时
# 每格只剩 136px，而最宽的「同时更新总览库」需要 128px，余量太薄，
# 收到 12px 给窄屏留出冗余（实测最小宽度 913 下每格 152px）。
OPTIONS_ROW_SPACING = 12

# 日志区高度（原来是写在 panels.py 里的字面量，统一收到令牌）
LOG_MIN_HEIGHT = 130
LOG_MAX_HEIGHT = 300

# 窗口尺寸：大屏保持设计尺寸不铺满，小屏按可用区域夹取（见 window._fit_to_screen）
DESIGN_SIZE = (940, 860)
WINDOW_MIN_WIDTH = 880           # 最小宽度的下限：标题栏左侧图标 + 右侧三个窗口按钮是定宽的

# 紧凑档：可用高度连最小高度都装不下时（1080p@150% / 1366×768）改用它。
# 只收紧内边距与行距，不动字号与定宽 —— 那两样一改就会换行、反而更高。
COMPACT_CARD_PADDING = (16, 8, 16, 8)
COMPACT_CARD_SPACING = 6
COMPACT_ROW_SPACING = 6
COMPACT_LOG_MIN_HEIGHT = 110

# 进度区（沿用 Tk 版教训：进度条与计数列必须定宽，否则说明文本会把它们挤走）
GAP = 10
BAR_WIDTH = 200
BAR_HEIGHT = 8                  # Fluent 默认 4px，200px 宽的横条太细
PCT_WIDTH = 52
STAGES_WIDTH = 64
COUNT_WIDTH = 96

# 日志区
LOG_MAX_LINES = 4000             # 超过这么多行就从头裁掉 1000 行（与 Tk 版一致）
LOG_VISIBLE_LINES = 12
LOG_FONT_FAMILIES = ("Cascadia Mono", "Consolas", "Courier New")
LOG_FONT_SIZE = 10

# 日志分级配色（light, dark）。**每一行都显式着色**（含 info）：
# - 只给「有色行」上色是不够的：新插入的文本会继承前一行的字符格式，错误红会串到后面所有行；
# - 而用空格式重置又会退回纯黑，深色主题下等于看不见。
# 所以这里连普通行一起定义，插入/重刷时统一套用。
LOG_COLORS = {
    "info": ("#1f2328", "#e6e6e6"),
    "error": ("#cf222e", "#ff7b72"),
    "warn": ("#9a6700", "#d29922"),
    "cache": ("#8250df", "#a371f7"),
    "success": ("#1a7f37", "#3fb950"),
}

# 品牌色（用于 Fluent 的强调色）
BRAND_COLOR = "#0969da"

# ---- 检查结果提示条（WrappedInfoBar）----
# 设计稿见 .dsh-scratch/20261202-infobar-redesign/。这里只放「没有现成令牌可复用」的：
# 语义色仍取 LOG_COLORS（与日志同一条口径，不另配一套）。
NOTICE_RADIUS = 8
NOTICE_BAR_W = 3.5              # 左侧强调条宽度
NOTICE_PAD_L = 16
NOTICE_PAD_R = 14
NOTICE_PAD_T = 13
NOTICE_PAD_B = 13
NOTICE_ICON = 18
NOTICE_ICON_GAP = 12            # 图标 → 文字
NOTICE_TITLE_GAP = 6            # 标题 → 正文
NOTICE_BODY_GAP = 4             # 正文行间额外间距（别让字挤在一起）
NOTICE_BTN_W = 86
NOTICE_BTN_H = 32
NOTICE_CLOSE = 22               # 关闭 × 的热区
NOTICE_CLOSE_MARGIN = 8         # × 距上边
NOTICE_TEXT_BTN_GAP = 16        # 正文右边界 → 按钮左边

# 提示条配色：语义色走 LOG_COLORS，其余是中性面（方案 B 不整块染色）
NOTICE_COLORS = {
    "light": {
        "card": "#ffffff",
        "border": "#e5e5e5",
        "title": "#1f2328",
        "body": "#57606a",
        "close": "#8c959f",
        "close_hover": "#efefef",
        "btn_bg": "#ffffff",
        "btn_border": "#d0d7de",
        "btn_text": "#1f2328",
    },
    "dark": {
        "card": "#2a2a2a",
        "border": "#3d3d3d",
        "title": "#ededed",
        "body": "#b4b4b4",
        "close": "#7d7d7d",
        "close_hover": "#4a4a4a",
        "btn_bg": "#363636",
        "btn_border": "#4a4a4a",
        "btn_text": "#eaeaea",
    },
}


def notice_colors(dark: bool) -> dict:
    """提示条的中性配色（语义色请另外用 `log_color`）。"""
    return NOTICE_COLORS["dark" if dark else "light"]


# 键盘焦点环（light, dark）。qfluentwidgets 的 CheckBox 不画焦点态，需要自己补一圈虚线框；
# 按钮/输入框自带焦点样式，不套用这个。
FOCUS_RING_COLOR = ("#0969da", "#539bf5")

# 「中断导出」按钮：透明底 + 次色描边，与主色的「开始导出」刻意拉开层次
# （中断只是停下，不是主操作）。Fluent 自带的基础按钮是实心浅灰，跟主按钮并排时
# 两个都像主操作，所以这里用 setCustomStyleSheet 套深浅两套 QSS。
INTERRUPT_BTN_COLORS = {
    "light": {
        "text": "#57606a",
        "border": "#d0d7de",
        "hover": "#f3f4f6",
        "pressed": "#e7e9ec",
    },
    "dark": {
        "text": "#a8b0ba",
        "border": "#3f444c",
        "hover": "#2b2f36",
        "pressed": "#34383f",
    },
}


def interrupt_button_qss(dark: bool) -> str:
    """「中断导出」按钮的 QSS（轮廓次色）。

    disabled 态只把文字与描边一起变淡、底色保持透明：Fluent 的 PushButton 禁用时
    仍会画自己的底，这里显式覆盖，保证「禁用了却和可点状态长得一样」不会发生
    （AGENTS.md 里那条硬约束）。
    """
    c = INTERRUPT_BTN_COLORS["dark" if dark else "light"]
    disabled_text = "#6e7681" if dark else "#b1b7be"
    return f"""
        QPushButton {{
            background-color: transparent;
            color: {c["text"]};
            border: 1px solid {c["border"]};
            border-radius: 5px;
            padding: 0 12px;
        }}
        QPushButton:hover {{
            background-color: {c["hover"]};
        }}
        QPushButton:pressed {{
            background-color: {c["pressed"]};
        }}
        QPushButton:disabled {{
            background-color: transparent;
            color: {disabled_text};
            border-color: {c["border"]};
        }}
    """


def log_font() -> QFont:
    """日志区等宽字体：首选项缺失时自动回落到系统等宽字体。"""
    font = QFont()
    try:
        font.setFamilies(list(LOG_FONT_FAMILIES))
    except AttributeError:  # 老 Qt 只有单字体族
        font.setFamily(LOG_FONT_FAMILIES[0])
    font.setPointSize(LOG_FONT_SIZE)
    font.setStyleHint(QFont.StyleHint.Monospace)
    return font


def log_color(level: str, dark: bool):
    """取某个日志级别在当前主题下的颜色；没有定义则返回 None（跟随默认前景色）。"""
    pair = LOG_COLORS.get(level or "")
    if not pair:
        return None
    from PyQt6.QtGui import QColor

    return QColor(pair[1] if dark else pair[0])
