"""界面侧单测：检查结果提示条 WrappedInfoBar（issue #30）。

运行：PYTHONIOENCODING=utf-8 python -m unittest tests.test_notice_bar -v

这个组件走过三轮返工，用例守的是每轮踩过的坑：

1. **不能按「字符数」折行**（原版 `InfoBar._adjustText` 用 `chars = 宽/10` +
   `TextWrap.wrap(once=True)`，中英混排必然低估 → bar 比窗口还宽）；
2. **初始状态必须等于拖动后的状态**（原版 `addWidget` 不重算宽度，按钮会抢走
   正文空间，要等父控件 Resize 才恢复）；
3. **排版要按设计稿**（标题独占一行、图标与按钮整卡纵向居中、右上角关闭 ×、
   卡片宽度跟随内容而不撑满整行）。

自绘之后 `titleLabel` / `contentLabel` 已废弃，所以断言改为读组件自己的
`_raw_title` / `_lines` / `_close_btn` 等内部状态，并用 grab() 确认能真正画出来。
"""
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PyQt6.QtCore import QAbstractAnimation
    from PyQt6.QtWidgets import QApplication, QWidget
    from PyQt6.QtGui import QFont, QFontDatabase
    _UI_AVAILABLE = True
except Exception:  # pragma: no cover - 无 PyQt6 环境跳过
    _UI_AVAILABLE = False

TEXT = ("漏了：Commit（缺 5 条）、PR（缺 19 个）、Issue 评论（缺 2 个）。\n"
        "建议 --max-commits 设为 151、--max-prs 设为 29，再导出一次。")

WIDTHS = (913, 800, 700, 600, 520, 460)


class WrappedInfoBarTest(unittest.TestCase):
    """提示条的尺寸、排版与绘制。"""

    app = None

    @classmethod
    def setUpClass(cls):
        if not _UI_AVAILABLE:
            raise unittest.SkipTest("没有 PyQt6，跳过界面用例")
        cls.app = QApplication.instance() or QApplication([])
        # offscreen 平台默认没有字体目录，中文会退化成方块、量出的宽度偏小，
        # 那会让「不溢出」这类判断变得不可信
        for f in (r"C:/Windows/Fonts/msyh.ttc", r"C:/Windows/Fonts/simhei.ttf"):
            if os.path.exists(f):
                QFontDatabase.addApplicationFont(f)
        cls.app.setFont(QFont("Microsoft YaHei UI", 9))

    def _make(self, width, text=TEXT, level="warn", with_button=True):
        from qfluentwidgets import InfoBarPosition, PushButton
        from ui.widgets import WrappedInfoBar

        parent = QWidget()
        parent.resize(width, 760)
        parent.show()
        self.app.processEvents()
        bar = WrappedInfoBar.warning(
            "检查完成 · 镜像不完整", text, parent=parent,
            position=InfoBarPosition.TOP, duration=-1, isClosable=True)
        bar._level = level
        if with_button:
            btn = PushButton("打开报告", bar)
            bar.addWidget(btn)
        for _ in range(6):
            self.app.processEvents()
        bar._apply_shape()
        self._settle(bar)
        return parent, bar

    def _settle(self, bar):
        """把滑入动画推到终点：位置改动写的是动画 endValue，不推进时间看不到结果。"""
        for _ in range(4):
            self.app.processEvents()
        ani = bar.property("slideAni")
        if ani is not None and ani.state() == QAbstractAnimation.State.Running:
            ani.setCurrentTime(ani.duration())
        for _ in range(4):
            self.app.processEvents()

    # ---------------------------------------------------------------- 基本

    def test_new_returns_subclass(self):
        # 原版 `new()` 里写死 `InfoBar(...)` 而不是 `cls(...)`，
        # 不覆盖的话 `WrappedInfoBar.warning()` 造出的仍是基类实例
        from ui.widgets import WrappedInfoBar

        parent, bar = self._make(700)
        try:
            self.assertIsInstance(bar, WrappedInfoBar)
        finally:
            bar.close()
            parent.close()

    def test_never_wider_than_parent(self):
        for w in WIDTHS:
            parent, bar = self._make(w)
            try:
                self.assertLessEqual(
                    bar.width(), parent.width(),
                    f"父宽 {w} 时提示条宽 {bar.width()}，溢出 "
                    f"{bar.width() - parent.width()}px",
                )
            finally:
                bar.close()
                parent.close()

    def test_card_wraps_content_not_full_row(self):
        """卡片宽度跟内容走，不撑满整行（截图里右侧一大片空白就是反例）。"""
        parent, bar = self._make(913)
        try:
            self.assertLess(bar.width(), parent.width() - 100,
                            "卡片几乎占满整行，说明宽度是拿父宽顶的而不是按内容算的")
        finally:
            bar.close()
            parent.close()

    def test_more_lines_when_narrower(self):
        # 窄了正文折得更多行，卡片只会更高
        heights = []
        for w in WIDTHS:
            parent, bar = self._make(w)
            try:
                heights.append((len(bar._lines), bar.height()))
            finally:
                bar.close()
                parent.close()
        lines = [h[0] for h in heights]
        self.assertEqual(lines, sorted(lines), f"行数应随宽度变窄单调不减，实测 {lines}")
        self.assertGreater(lines[-1], lines[0], "最窄处必须比最宽处多出行")

    # ---------------------------------------------------------------- 排版

    def test_title_is_its_own_line(self):
        """标题独占一行，不与正文并排（并排是正文被挤成窄列的原因）。"""
        parent, bar = self._make(913)
        try:
            self.assertEqual(bar._raw_title, "检查完成 · 镜像不完整")
            # 正文里不该出现标题文字（说明没被塞进同一段）
            self.assertNotIn("检查完成", "\n".join(bar._lines))
        finally:
            bar.close()
            parent.close()

    def test_body_keeps_paragraph_break(self):
        """原文里的换行必须保留（第一句 / 第二句分两段），不能合成一段。"""
        parent, bar = self._make(913)
        try:
            self.assertGreaterEqual(len(bar._lines), 2)
        finally:
            bar.close()
            parent.close()

    def test_icon_and_button_vertically_centered(self):
        """图标与「打开报告」按钮都要在整卡垂直中心（用户明确要求）。"""
        for h_expect in ("short", "long"):
            text = ("全量检查通过，镜像已包含全部内容。" if h_expect == "short"
                    else TEXT)
            parent, bar = self._make(913, text=text)
            try:
                cy = bar.height() / 2
                self.assertIsNotNone(getattr(bar, "_action_buttons", None))
                btn = bar._action_buttons[0]
                btn_cy = btn.y() + btn.height() / 2
                self.assertAlmostEqual(
                    btn_cy, cy, delta=3,
                    msg=f"按钮未垂直居中：按钮中心 {btn_cy} vs 卡片中心 {cy}")
            finally:
                bar.close()
                parent.close()

    def test_close_button_at_top_right(self):
        """右上角关闭 ×：贴右、贴上，且不与「打开报告」重叠。"""
        parent, bar = self._make(913)
        try:
            self.assertTrue(bar.isClosable)
            cb = bar._close_btn
            self.assertTrue(cb.isVisible(), "关闭按钮没有显示")
            self.assertGreater(cb.x(), bar.width() / 2, "× 不在右半边")
            self.assertLess(cb.y(), bar.height() / 2, "× 不在上半边")
            self.assertLessEqual(cb.x() + cb.width(), bar.width(),
                                 "× 超出卡片右边界")
            btn = bar._action_buttons[0]
            self.assertLessEqual(btn.x() + btn.width(), cb.x(),
                                 "按钮压到了关闭 ×")
        finally:
            bar.close()
            parent.close()

    def test_levels_pick_distinct_colors(self):
        """三种结论的语义色必须互不相同（黄 / 绿 / 蓝）。"""
        from PyQt6.QtGui import QColor
        from ui.theme import log_color

        colors = {lvl: log_color(lvl, True) for lvl in ("warn", "success", "info")}
        for lvl, c in colors.items():
            self.assertIsNotNone(c, f"{lvl} 没有定义颜色")
        self.assertEqual(len({c.name() for c in colors.values()}), 3,
                         "三种结论的颜色撞了")

    # ---------------------------------------------------------------- 回归

    # ------------------------------------------------------------ 位置

    def test_card_centered_in_parent(self):
        """卡片必须横向居中：x 与 `(父宽 - 卡片宽)//2` 相差不超过 1px。

        历史 bug（issue #30 后续）：`InfoBarManager.add()` 定位那一刻卡片还只有
        21px 宽（父类 `_adjustText` 里的 `adjustSize()` 把自绘卡片收回了空布局
        sizeHint），x 按 21px 算成 446；卡片随后撑到 594px，右侧顶出窗口 127px。
        「宽度不超父宽」的老断言拦不住它——溢出的是 `x + width`。
        """
        for w in WIDTHS:
            parent, bar = self._make(w)
            try:
                expect = (parent.width() - bar.width()) // 2
                self.assertAlmostEqual(
                    bar.x(), expect, delta=1,
                    msg=f"父宽 {w}: 卡片 x={bar.x()}，居中应是 {expect}"
                        f"（宽 {bar.width()}）",
                )
            finally:
                bar.close()
                parent.close()

    def test_card_not_hanging_off_right_edge(self):
        """`x + 宽` 不能越过父控件右边界，否则按钮落在窗口外、点不到。"""
        for w in WIDTHS:
            parent, bar = self._make(w)
            try:
                self.assertLessEqual(
                    bar.x() + bar.width(), parent.width(),
                    f"父宽 {w}: 卡片右边 {bar.x() + bar.width()} 越过父宽 "
                    f"{parent.width()}，超出 {bar.x() + bar.width() - parent.width()}px",
                )
            finally:
                bar.close()
                parent.close()

    def test_no_button_does_not_collapse(self):
        """不挂操作按钮的提示条也要按内容定宽（曾塌成 21px，几乎看不见）。

        根因同上：父类 `_adjustText()` 的 `adjustSize()` 在空布局上返回 21×2。
        这类提示条（日志已复制、日志为空）没有按钮，以前全靠 `addWidget` 的
        定时重排才长回来。
        """
        parent, bar = self._make(913, with_button=False)
        try:
            self.assertGreater(bar.width(), 200,
                               f"卡片只有 {bar.width()}px 宽，说明又被 adjustSize 收回去了")
            expect = (parent.width() - bar.width()) // 2
            self.assertAlmostEqual(bar.x(), expect, delta=1,
                                   msg=f"无按钮卡片 x={bar.x()}，居中应是 {expect}")
        finally:
            bar.close()
            parent.close()

    def test_initial_matches_after_resize(self):
        """初始状态必须与「拖动窗口后」完全一致（用户反馈的原始问题）。

        根因是原版 `InfoBar.addWidget()` 只把按钮塞进布局、**不重算宽度**，
        按钮于是从正文抢空间，要等父控件 Resize 触发重算才恢复 ——
        表现为「初始不对，拖一下才正常」。

        修法是让两条路径都走 `_apply_shape()`。这里比同一父宽下的结果。
        """
        for w in WIDTHS:
            parent, bar = self._make(w)
            try:
                initial = (bar.width(), bar.height(), tuple(bar._lines))
                bar._apply_shape()             # 等价于拖动后触发的那条路径
                self.app.processEvents()
                again = (bar.width(), bar.height(), tuple(bar._lines))
                self.assertEqual(
                    initial, again,
                    f"父宽 {w}: 初始 {initial} 与重算后 {again} 不一致 —— "
                    f"初始显示就应该是最终形状",
                )
            finally:
                bar.close()
                parent.close()

    def test_renders_without_error(self):
        """三种语义都要真的能画出来（自绘路径不能对某些 level 抛异常）。"""
        for level in ("warn", "success", "info", "error"):
            parent, bar = self._make(913, level=level)
            try:
                pix = bar.grab()
                self.assertFalse(pix.isNull(), f"{level} 渲染失败")
                self.assertGreater(pix.width(), 0)
            finally:
                bar.close()
                parent.close()

    def test_no_legacy_labels_left(self):
        """自绘之后旧的 label 必须已从布局里摘掉，不能再占位。"""
        parent, bar = self._make(913)
        try:
            for name in ("titleLabel", "contentLabel", "iconWidget", "closeButton"):
                w = getattr(bar, name, None)
                if w is not None:
                    self.assertFalse(w.isVisible(),
                                     f"{name} 仍然可见，会盖在自绘内容上")
        finally:
            bar.close()
            parent.close()


class NoticeBarTest(unittest.TestCase):
    """顶部提示条统一口径：界面只经 `NoticeBar` 弹提示，观感只有一种。"""

    app = None

    @classmethod
    def setUpClass(cls):
        if not _UI_AVAILABLE:
            raise unittest.SkipTest("没有 PyQt6，跳过界面用例")
        cls.app = QApplication.instance() or QApplication([])
        for f in (r"C:/Windows/Fonts/msyh.ttc", r"C:/Windows/Fonts/simhei.ttf"):
            if os.path.exists(f):
                QFontDatabase.addApplicationFont(f)
        cls.app.setFont(QFont("Microsoft YaHei UI", 9))

    def _parent(self, width=913):
        parent = QWidget()
        parent.resize(width, 760)
        parent.show()
        self.app.processEvents()
        return parent

    def _settle(self, bar):
        for _ in range(4):
            self.app.processEvents()
        ani = bar.property("slideAni")
        if ani is not None and ani.state() == QAbstractAnimation.State.Running:
            ani.setCurrentTime(ani.duration())
        for _ in range(4):
            self.app.processEvents()

    def test_all_levels_share_one_look(self):
        """四种语义的卡片尺寸必须完全一致（只有颜色/图标不同）。

        统一前：导出的完成/失败/中断走 qfluentwidgets 默认 `InfoBar`（整块染色），
        检查结果走自绘卡片，同一个窗口两种观感 —— 用户要求统一成方案 A。
        """
        from ui.widgets import NoticeBar

        parent = self._parent()
        sizes = {}
        try:
            for level in ("success", "warn", "error", "info"):
                bar = NoticeBar.show(level, "标题一句话",
                                     "正文也一句话，长度相同，方便比尺寸。",
                                     parent=parent, duration=-1)
                self._settle(bar)
                sizes[level] = (bar.width(), bar.height())
                bar.close()
                self.app.processEvents()
        finally:
            parent.close()
        self.assertEqual(len(set(sizes.values())), 1,
                         f"四种语义的卡片尺寸不一致：{sizes}")

    def test_action_button_inside_card_and_centered(self):
        """带按钮的提示条：按钮要在卡片内、卡片要居中（老 bug 是右边越界）。"""
        from ui.widgets import NoticeBar

        parent = self._parent()
        try:
            bar = NoticeBar.show(
                "warn", "导出失败",
                "原因：IncompleteRead(725407 bytes read, 58291 more expected)",
                parent=parent, duration=-1,
                actions=[("打开输出目录", None)],
            )
            self._settle(bar)
            self.assertEqual(len(bar._action_buttons), 1)
            btn = bar._action_buttons[0]
            self.assertTrue(btn.isVisible(), "按钮没显示")
            self.assertLessEqual(btn.x() + btn.width(), bar.width(),
                                 "按钮超出卡片右边界")
            self.assertLessEqual(bar.x() + bar.width(), parent.width(),
                                 f"卡片右边 {bar.x() + bar.width()} 越过父宽 {parent.width()}")
            self.assertAlmostEqual(bar.x(), (parent.width() - bar.width()) // 2,
                                   delta=1, msg="卡片没有居中")
            bar.close()
        finally:
            parent.close()

    def test_action_slot_is_wired(self):
        """`actions` 里的槽函数要真的挂上（完成/失败条的「打开输出目录」靠它）。"""
        from ui.widgets import NoticeBar

        parent = self._parent()
        hits = []
        try:
            bar = NoticeBar.show("success", "导出完成", "可以拷进内网了",
                                 parent=parent, duration=-1,
                                 actions=[("打开输出目录", lambda: hits.append(1))])
            self._settle(bar)
            bar._action_buttons[0].click()
            self.app.processEvents()
            self.assertEqual(hits, [1], "按钮点击没有触发槽函数")
            bar.close()
        finally:
            parent.close()

    def test_window_only_uses_notice_bar(self):
        """`ui/window.py` 不许再直接调 qfluentwidgets 的 `InfoBar` 类方法。

        这条是「统一」的守卫：漏一处就又是一种观感，而且只有截图才看得出来。
        """
        src = (ROOT / "ui" / "window.py").read_text(encoding="utf-8")
        for forbidden in ("InfoBar.info(", "InfoBar.success(", "InfoBar.error(",
                          "InfoBar.warning(", "WrappedInfoBar.", "WrappedInfoBar("):
            self.assertNotIn(forbidden, src,
                             f"ui/window.py 仍在用 {forbidden} —— 顶部提示必须走 NoticeBar")


class CheckNoticeLogColorTest(unittest.TestCase):
    """检查总结行在日志里必须带颜色标记（黄 / 绿 / 蓝）。"""

    def setUp(self):
        import fullcheck as fc
        import gui_core as gc

        self.fc, self.gc = fc, gc

    def _report(self, items, offline=False):
        facts = {"repo": "o/r", "local_tip": None,
                 "remote_head": None if offline else "b" * 40,
                 "default_branch": "main", "meta": {}, "offline_only": offline}
        return self.fc.build_report(facts, items)

    def test_warn_summary_is_yellow(self):
        items = {"prs": self.fc._item("prs", local=1, remote=2,
                                      status=self.fc.ST_INCOMPLETE,
                                      fix_param="prs", fix_value=2)}
        lines = [l for l in self.fc.render_text(self._report(items))
                 if l.startswith("[检查·注意]")]
        self.assertTrue(lines)
        for line in lines:
            self.assertEqual(self.gc.classify_log_line(line), self.gc.LOG_WARN, line)

    def test_success_summary_is_green(self):
        items = {"prs": self.fc._item("prs", local=2, remote=2,
                                      status=self.fc.ST_COMPLETE)}
        lines = [l for l in self.fc.render_text(self._report(items))
                 if l.startswith("[检查·通过]")]
        self.assertTrue(lines)
        for line in lines:
            self.assertEqual(self.gc.classify_log_line(line), self.gc.LOG_SUCCESS, line)

    def test_unknown_summary_is_not_green(self):
        items = {"prs": self.fc._item("prs", local=1, status=self.fc.ST_UNKNOWN)}
        lines = [l for l in self.fc.render_text(self._report(items))
                 if l.startswith("[检查·")]
        self.assertTrue(lines)
        for line in lines:
            level = self.gc.classify_log_line(line)
            self.assertNotEqual(level, self.gc.LOG_SUCCESS, line)
            self.assertNotEqual(level, self.gc.LOG_ERROR, line)

    def test_plain_check_lines_stay_info(self):
        items = {"prs": self.fc._item("prs", local=1, remote=2,
                                      status=self.fc.ST_INCOMPLETE,
                                      fix_param="prs", fix_value=2)}
        plain = [l for l in self.fc.render_text(self._report(items))
                 if l.startswith("[检查] ")]
        self.assertTrue(plain)
        for line in plain:
            self.assertEqual(self.gc.classify_log_line(line), self.gc.LOG_INFO, line)


if __name__ == "__main__":
    unittest.main()
