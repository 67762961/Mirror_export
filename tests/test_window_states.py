"""界面侧单测：主窗口的互斥守卫与六态收尾（P1-3）。

运行：PYTHONIOENCODING=utf-8 python -m unittest tests.test_window_states -v

这是 `ui/window.py`（1070 行控制器）的第一个测试文件。此前它只被
`test_notice_bar.py` 按**源码文本**检查过一次（`test_window_only_uses_notice_bar`），
从未被实例化 —— P1-3 那种「两侧守卫不对称」的问题正是无覆盖区的必然产物。

守的是什么（每条都对着一次实测）：
1. **导出与检查共用一份判据**：`_start()` 曾经只查 `self.worker.is_alive()`，
   而 `_check_full()` 查的是 `_check_busy()`（两者都查）。检查进行中按 `Enter`
   （走 `QShortcut`，不受按钮禁用态约束）会真的并发起第二个工作线程。
2. **判据要看「标志位 OR 线程存活」**：工作线程已退出、但终态信号还在队列里
   没被 `_poll` 消费时，只查 `is_alive()` 会放行（实测这个 80ms 窗口能起导出 #2）。
3. **三个终态分支都要清标志**：漏一个，守卫就永远认为「还在忙」，用户只能重启。
4. **忙提示必须幂等**：`Enter` 的 `QShortcut.autoRepeat()` 是 True，按住会连发。
5. **检查的失败/中断用自己的文案**：旧代码弹的是「导出失败」「已中断导出」，
   与同一屏幕上的状态栏「检查失败：…」自相矛盾。

测试基建的两个坑（踩过，别重犯）：
- **`QApplication` 必须是模块级强引用**：不持有它，第二次 `MainWindow()` 会抛
  `RuntimeError: wrapped C/C++ object of type QConfig has been deleted`。
- **`_warn()` 是模态 `MessageBox.exec()`**：不替换掉它，测试会永久挂住（没有事件循环）。
  同理不要 `w.show()` + `QTest.keyClick`（offscreen 下也会挂），直接调 `_start()`。
"""
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 必须在 import PyQt6 之前设：没有显示服务器时走 offscreen 平台
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PyQt6.QtWidgets import QApplication
    import gui_core
    import ui.window
    from ui import window as window_mod
    _UI_AVAILABLE = True
except Exception:  # pragma: no cover - 无 PyQt6 环境跳过
    _UI_AVAILABLE = False


# 模块级强引用：不持有 QApplication，PyQt 会回收它、连带删掉 qfluentwidgets 的 qconfig
_APP = None
_TMP = None

# 用例之间保存/还原的模块级名字（ui.window 是有状态模块）
_SAVED = {}


class _Closable:
    """只有一个 close() 的替身，供 `_notify_busy` 的幂等逻辑调用。"""

    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _StubBar:
    """提示条记录器：不真实建卡片，避免 2 秒定时器渗到下一个用例。"""

    calls = []

    @classmethod
    def _record(cls, level):
        def f(*args, **kwargs):
            # 两种签名都要接：NoticeBar.show(level, title, content, ...)
            # 与 NoticeBar.info(title, content, ...)
            if len(args) >= 3:
                title, content = args[1], args[2]
            elif len(args) == 2:
                title, content = args[0], args[1]
            else:
                title, content = "", ""
            bar = _Closable()
            cls.calls.append((level, title, content, bar))
            return bar
        return f


_StubBar.show = _StubBar._record("info")
_StubBar.info = _StubBar._record("info")
_StubBar.success = _StubBar._record("success")
_StubBar.warning = _StubBar._record("warning")
_StubBar.error = _StubBar._record("error")


class _StubExport:
    """替身导出核心：`export()` 一直阻塞到 `release`，用来把线程钉在「进行中」。"""

    ExportCancelled = type("ExportCancelled", (BaseException,), {})
    release = threading.Event()
    entered = threading.Event()
    calls = 0

    @classmethod
    def export(cls, args):
        cls.calls += 1
        cls.entered.set()
        cls.release.wait(10)  # 兜底超时：任何情况下都不让线程永久挂住

    @staticmethod
    def request_cancel():
        return None

    @staticmethod
    def reset_cancel():
        return None


class _StubFullcheck:
    """替身检查核心：与导出同一个阻塞手法。"""

    @classmethod
    def run(cls, args):
        _StubExport.entered.set()
        _StubExport.release.wait(10)
        return {"brief": {"level": "success", "lines": ["全量检查通过"]}}


class WindowStatesTest(unittest.TestCase):
    """互斥守卫 + `_poll` 六态收尾。"""

    @classmethod
    def setUpClass(cls):
        global _APP, _TMP
        if not _UI_AVAILABLE:
            raise unittest.SkipTest("没有 PyQt6 / qfluentwidgets，跳过界面用例")
        _APP = QApplication.instance() or QApplication([])
        _TMP = tempfile.mkdtemp(prefix="mirror-win-states-")
        # 记住真身，tearDownClass 原样换回去（同进程还有别的测试文件）
        _SAVED["TOKEN_CACHE_FILE"] = window_mod.TOKEN_CACHE_FILE
        _SAVED["export_mod"] = window_mod.export_mod
        _SAVED["fullcheck_mod"] = window_mod.fullcheck_mod
        _SAVED["NoticeBar"] = window_mod.NoticeBar
        _SAVED["theme"] = (
            window_mod.theme_manager.load_theme,
            window_mod.theme_manager.apply_theme,
        )
        _SAVED["gui_cache"] = gui_core.TOKEN_CACHE_FILE

        # 不读开发机的真实 Token：两个名字都要改（window 里是 from 导入的副本）
        cache = Path(_TMP) / "gh_token_cache.json"
        window_mod.TOKEN_CACHE_FILE = cache
        gui_core.TOKEN_CACHE_FILE = cache
        # 不碰注册表里的主题偏好、也不改进程级主题
        window_mod.theme_manager.load_theme = lambda: "auto"
        window_mod.theme_manager.apply_theme = lambda name: None

    @classmethod
    def tearDownClass(cls):
        window_mod.TOKEN_CACHE_FILE = _SAVED["TOKEN_CACHE_FILE"]
        window_mod.export_mod = _SAVED["export_mod"]
        window_mod.fullcheck_mod = _SAVED["fullcheck_mod"]
        window_mod.NoticeBar = _SAVED["NoticeBar"]
        window_mod.theme_manager.load_theme, window_mod.theme_manager.apply_theme = _SAVED["theme"]
        gui_core.TOKEN_CACHE_FILE = _SAVED["gui_cache"]
        if _TMP:
            shutil.rmtree(_TMP, ignore_errors=True)

    def setUp(self):
        window_mod.export_mod = _StubExport
        window_mod.fullcheck_mod = _StubFullcheck
        window_mod.NoticeBar = _StubBar
        _StubExport.release.clear()
        _StubExport.entered.clear()
        _StubExport.calls = 0
        _StubBar.calls = []

        self.w = window_mod.MainWindow()
        # 80ms 的 QTimer 会在用例断言期间偷走队里的状态，关掉它、全部显式 _poll()
        self.w.timer.stop()
        # _warn 是模态 MessageBox.exec()，不换掉会永久挂住
        self.warns = []
        self.w._warn = lambda title, content: self.warns.append((title, content))

        out = Path(_TMP) / "out"
        out.mkdir(parents=True, exist_ok=True)
        self.w.page.repo_edit.setText("octocat/hello-world")
        self.w.page.out_edit.setText(str(out))
        self.w.page.token_edit.setText("ghp_" + "x" * 30)

    def tearDown(self):
        _StubExport.release.set()
        for thread in (self.w.worker, self.w.check_worker):
            if thread is not None and thread.is_alive():
                thread.join(timeout=5)
        self.w.timer.stop()
        self.w.close()

    # ---------- 小工具 ----------
    def _start_export(self):
        """起一次导出并等它真的跑进 export()（不依赖 sleep）。"""
        self.w._start()
        self.assertTrue(_StubExport.entered.wait(3), "导出线程没有真正跑起来")

    def _alive_bars(self):
        return [bar for bar in _StubBar.calls if not bar[3].closed]

    # ---------- 互斥守卫（P1-3） ----------
    def test_start_blocked_while_checking(self):
        """检查进行中按 Enter（或点按钮）不许起导出线程 —— P1-3 本体。"""
        self.w._checking = True
        self.w._start()
        self.assertIsNone(self.w.worker, "检查进行中仍然起了导出线程（P1-3）")
        self.assertEqual(len(_StubBar.calls), 1, "被挡住时应当给一条提示，不能静默返回")
        self.assertEqual(_StubBar.calls[0][0], "info")
        self.assertEqual(_StubBar.calls[0][1], "正在忙")
        self.assertEqual(self.warns, [], "忙提示不该再用模态框")

    def test_start_blocked_when_check_flag_set_but_thread_dead(self):
        """检查线程已退出、`__CHECK_DONE__` 还没被消费 —— 这个窗口也算忙。"""
        self.w._checking = True
        self.w.check_worker = type(
            "DeadThread", (),
            {"is_alive": staticmethod(lambda: False),
             "join": staticmethod(lambda timeout=None: None)},
        )()
        self.w._start()
        self.assertIsNone(self.w.worker, "终态信号滞留期起了导出线程")

    def test_start_blocked_when_done_signal_pending(self):
        """导出 #1 线程已退出但 `__DONE__` 滞留队列 —— 不许起导出 #2。"""
        self._start_export()
        _StubExport.release.set()
        self.w.worker.join(timeout=10)
        self.assertFalse(self.w.worker.is_alive())
        _StubExport.release.clear()
        _StubExport.entered.clear()
        before = _StubExport.calls
        self.w._start()
        self.assertEqual(
            _StubExport.calls, before,
            "滞留的 __DONE__ 还没消费，却又起了一个导出线程",
        )

    def test_start_blocked_while_exporting(self):
        """导出中二次 `_start()` 不产生第二个线程（守住现有行为）。"""
        self._start_export()
        first = self.w.worker
        self.w._start()
        self.assertIs(self.w.worker, first, "导出中起了第二个线程")

    def test_start_allowed_when_idle(self):
        """空闲时必须能起导出 —— 防「把守卫写成一律拦住」的假通过。"""
        self.w._start()
        self.assertTrue(_StubExport.entered.wait(3), "空闲时导出线程没起来")
        self.assertEqual(_StubExport.calls, 1)

    def test_check_blocked_while_exporting(self):
        """导出中不许发起检查（守住现有行为）。"""
        self._start_export()
        self.w._check_full()
        self.assertIsNone(self.w.check_worker, "导出中起了检查线程")

    def test_check_blocked_while_checking(self):
        """检查中不许再发起第二次检查（守住现有行为）。"""
        self.w._checking = True
        self.w.check_worker = type(
            "AliveThread", (),
            {"is_alive": staticmethod(lambda: True),
             "join": staticmethod(lambda timeout=None: None)},
        )()
        first = self.w.check_worker
        self.w._check_full()
        self.assertIs(self.w.check_worker, first, "检查中起了第二个检查线程")

    def test_busy_notice_is_idempotent(self):
        """按住 Enter 连发时，忙提示只留一条（`QShortcut.autoRepeat()` 为 True）。"""
        self.w._checking = True
        self.w._start()
        self.w._start()
        self.w._start()
        self.assertEqual(len(_StubBar.calls), 3, "三次触发应当各产生一条卡")
        self.assertEqual(
            len(self._alive_bars()), 1,
            "忙提示没有收敛成一条，按住 Enter 会叠成一摞",
        )

    # ---------- `_poll` 六态收尾 ----------
    def test_poll_done_restores_params_and_flags(self):
        """`__DONE__`：清 `_exporting`、解锁参数控件。"""
        self._start_export()
        _StubExport.release.set()
        self.w.worker.join(timeout=10)
        self.w._poll()
        self.assertFalse(self.w._exporting, "__DONE__ 之后 _exporting 没清")
        self.assertEqual(self.w._busy_kind(), "", "导出结束后仍被认为在忙（会锁死）")
        self.assertTrue(self.w.page.repo_edit.isEnabled(), "参数控件没有解锁")
        self.assertTrue(self.w.page.profile_combo.isEnabled())

    def test_poll_check_done_restores_controls(self):
        """`__CHECK_DONE__`：清 `_checking`、恢复按钮，且之后能立刻再导出。"""
        self.w._checking = True
        self.w.page.action.set_checking(True)
        self.w.q.put("__CHECK_DONE__")
        self.w._poll()
        self.assertFalse(self.w._checking)
        self.assertEqual(self.w._busy_kind(), "", "检查结束后仍被认为在忙（会锁死）")
        self.assertTrue(self.w.page.action.run_btn.isEnabled())
        self.assertTrue(self.w.page.action.check_btn.isEnabled())
        self.assertTrue(self.w.page.open_btn.isEnabled())
        # 不死锁：收尾后必须能真的起下一轮
        self.w._start()
        self.assertTrue(_StubExport.entered.wait(3), "检查收尾后无法再导出（死锁）")

    def test_poll_check_fail_restores_controls(self):
        """`__CHECK_FAIL__`：清 `_checking`、按钮恢复、进度条走失败态。"""
        self.w._checking = True
        self.w.page.action.set_checking(True)
        self.w._check_log = ["[错误] 假的检查失败"]
        self.w.q.put("__CHECK_FAIL__")
        self.w._poll()
        self.assertFalse(self.w._checking)
        self.assertEqual(self.w._busy_kind(), "")
        self.assertTrue(self.w.page.action.check_btn.isEnabled())

    def test_poll_check_stopped_does_not_report_failure(self):
        """`__CHECK_STOPPED__` 是用户主动操作，不许报成 error 级。"""
        self.w._checking = True
        self.w.page.action.set_checking(True)
        self.w.q.put("__CHECK_STOPPED__")
        self.w._poll()
        self.assertFalse(self.w._checking)
        levels = [level for level, _t, _c, _b in _StubBar.calls]
        self.assertNotIn("error", levels, "用户中断被报成了错误")
        self.assertIn("warning", levels, "用户中断应当是 warning")

    # ---------- 检查侧文案 ----------
    def test_check_fail_uses_check_wording(self):
        """检查失败不许说「导出失败」（状态栏写的是「检查失败：…」）。"""
        self.w._checking = True
        self.w.page.action.set_checking(True)
        self.w._check_log = ["[错误] 假的检查失败"]
        self.w.q.put("__CHECK_FAIL__")
        self.w._poll()
        titles = [title for level, title, _c, _b in _StubBar.calls if level == "error"]
        self.assertTrue(titles, "检查失败没有弹提示")
        self.assertEqual(titles[-1], "检查失败", f"检查失败用了导出文案：{titles[-1]!r}")

    def test_check_stopped_uses_check_wording(self):
        """检查中断不许说「已中断导出」，正文也不许提「断点续传」。"""
        self.w._checking = True
        self.w.page.action.set_checking(True)
        self.w.q.put("__CHECK_STOPPED__")
        self.w._poll()
        warnings = [(title, content) for level, title, content, _b in _StubBar.calls
                    if level == "warning"]
        self.assertTrue(warnings, "检查中断没有弹提示")
        title, content = warnings[-1]
        self.assertEqual(title, "已中断检查", f"检查中断用了导出文案：{title!r}")
        self.assertNotIn("断点续传", content, "检查没有断点续传，这话是从导出抄来的")

    def test_check_fail_fallback_says_check_not_export(self):
        """检查失败且本轮日志为空时，兜底句也不许说「导出失败」。

        `summarize_failure()` 的默认兜底串是「导出失败，详见日志」，检查侧必须
        显式传 `fallback=`，否则同一张卡片里标题「检查失败」、正文「导出失败」。
        """
        self.w._checking = True
        self.w.page.action.set_checking(True)
        self.w._check_log = []      # 本轮检查日志为空
        self.w._run_log = []        # 上一轮导出日志也为空
        self.w.q.put("__CHECK_FAIL__")
        self.w._poll()
        errors = [(title, content) for level, title, content, _b in _StubBar.calls
                  if level == "error"]
        self.assertTrue(errors, "检查失败没有弹提示")
        _title, content = errors[-1]
        self.assertNotIn("导出失败", content, f"检查失败的正文仍说导出失败：{content!r}")
        self.assertIn("检查失败", content, f"兜底句没有换成检查口径：{content!r}")

    # ---------- 标志卡死（P-1 / P-2 的回归守卫） ----------
    def test_start_survives_thread_start_failure(self):
        """后台线程起不来时必须回滚 `_exporting`，否则两个入口一起永久锁死。

        `_exporting` 是守卫的硬条件，而 `__DONE__` 永远不会来 —— 标志留成 True
        就再也清不掉，用户只能重启程序。
        """
        original = threading.Thread.start

        def boom(_self):
            raise RuntimeError("can't start new thread")

        threading.Thread.start = boom
        try:
            with self.assertRaises(RuntimeError):
                self.w._start()
        finally:
            threading.Thread.start = original

        self.assertFalse(self.w._exporting, "线程起不来时 _exporting 没回滚")
        self.assertEqual(self.w._busy_kind(), "", "启动失败后仍被认为在忙（会锁死）")
        # 关键：必须还能重试
        self.w._start()
        self.assertTrue(_StubExport.entered.wait(3), "启动失败后无法重试（死锁）")

    def test_check_survives_thread_start_failure(self):
        """检查侧同构：`_checking` 也要回滚，否则检查与导出双双失效。"""
        original = threading.Thread.start

        def boom(_self):
            raise RuntimeError("can't start new thread")

        threading.Thread.start = boom
        try:
            with self.assertRaises(RuntimeError):
                self.w._check_full()
        finally:
            threading.Thread.start = original

        self.assertFalse(self.w._checking, "线程起不来时 _checking 没回滚")
        self.assertEqual(self.w._busy_kind(), "", "启动失败后仍被认为在忙（会锁死）")

    def test_poll_clears_flag_before_touching_ui(self):
        """终态分支必须先清标志再看 UI：`progress.set_*()` 抛异常时也不能锁死。

        `_end_check()` / `_end_export()` 排在 `progress` 调用之后的话，一旦控件
        已销毁、`set_done()` 抛异常，标志就永远留在 True。
        """
        self.w._checking = True
        self.w.page.action.set_checking(True)

        def boom():
            raise RuntimeError("模拟控件已销毁")

        self.w.page.progress.set_done = boom
        with self.assertRaises(RuntimeError):
            self.w.q.put("__CHECK_DONE__")
            self.w._poll()

        self.assertFalse(self.w._checking, "进度条抛异常时 _checking 没清掉（会锁死）")
        self.assertEqual(self.w._busy_kind(), "", "UI 异常后仍被认为在忙")


if __name__ == "__main__":
    unittest.main()
