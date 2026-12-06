"""主窗口与控制器。

窗口只做三件事：把 Fluent 控件摆好（ui.panels）、把组合/Token/进度这些状态
搬进搬出、以及用后台线程跑导出核心。导出核心的调用方式保持不变：
`export.export(args)` + stdout 的 `__PROGRESS__{json}` 机器行。

历史契约（换 UI 不改语义，改这里之前先读 ARCHITECTURE §4.2）：
- 组合缓存读写全部走 gui_core，写盘失败必须让用户看见；
- Token 真值存 `_token_plain`，输入框可能只是掩码；
- 导出期间锁定**全部**参数控件（工作线程结束时会把启动时的快照写回磁盘）；
- 工作线程异常必须兜住 `BaseException`（`export()` 参数校验失败抛 SystemExit），
  且 `__DONE__` / `__FAIL__` 必达，两条分支恢复同一组控件。
"""

from __future__ import annotations

import os
import json
import queue
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path

from PyQt6.QtCore import QSize, Qt, QTimer
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import QApplication, QFileDialog
from qfluentwidgets import (
    MessageBox,
    qconfig,
)
from qfluentwidgets.window.fluent_window import FluentWindowBase

from gui_core import (
    DEFAULT_PROFILE,
    LogWriter,
    TOKEN_CACHE_FILE,
    active_profile,
    app_root,
    delete_profile,
    exe_dir,
    get_profile,
    list_profiles,
    mask_token,
    parse_progress,
    rename_profile,
    summarize_failure,
    upsert_profile,
)

from . import theme_manager
from .icons import app_icon
from .panels import ExportPage
from .theme import DESIGN_SIZE, WINDOW_MIN_WIDTH
from .widgets import NoticeBar, TextInputDialog

ROOT = app_root()
EXE_DIR = exe_dir()

try:
    import export as export_mod
except Exception:
    export_mod = None

try:
    import fullcheck as fullcheck_mod
except Exception:
    fullcheck_mod = None


class MainWindow(FluentWindowBase):
    """单页 Fluent 窗口：左侧无导航栏，标题栏以下是导出表单。"""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Mirror_export")
        self.resize(*DESIGN_SIZE)
        self.setWindowIcon(app_icon())

        self._profile_names: dict[str, str] = {}
        self._token_plain: str = ""
        self._selected_profile: str = ""
        self._loading_profile: bool = False
        self.q: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        # 检查是**独立线程**：它复用同一个队列与进度条，但有自己的终止信号与日志快照
        self.check_worker: threading.Thread | None = None
        self._check_log: list[str] = []
        self._last_check: dict | None = None
        # 本轮是否在检查中：失败摘要只取本轮日志（与导出的 _run_log 同口径）
        self._checking = False
        # 本轮是否在导出中：与 _checking 对称。不能只靠 worker.is_alive() ——
        # 线程退出与 __DONE__ 被 _poll 消费之间还有一个轮询周期，那段时间里
        # 控件仍是锁定态，但 is_alive() 已经是 False（实测能顶开第二个导出）。
        self._exporting = False
        # 上一条「正在忙」提示卡：Enter 的 QShortcut 开着自动重复，必须幂等
        self._busy_bar = None
        # 本轮导出期间产生的人类可读日志（不含 __PROGRESS__ 机器行），
        # 用于失败时挑一句摘要放到状态栏，不必让用户翻整段 traceback
        self._run_log: list[str] = []

        # 内容从标题栏下方开始（高度取自 Fluent 标题栏自身的定高，不写死）
        self.hBoxLayout.setContentsMargins(0, self.titleBar.height(), 0, 0)
        self.page = ExportPage(self)
        self.stackedWidget.addWidget(self.page)
        self.stackedWidget.setCurrentWidget(self.page)
        self.hBoxLayout.addWidget(self.stackedWidget, 1)

        # 最小尺寸**由内容推导**，不写死：页面直接排卡片（没有滚动区兜底），
        # 最小高度就等于「标题栏 + 全部卡片 + 操作栏 + 日志下限 + 状态栏」。
        # 写死一个比内容小的值 → 窗口能被拖到卡片互相压扁，正是要修的那个毛病。
        # 必须放在 page 加进 stackedWidget 之后，此前 minimumSizeHint() 还是空的。
        self._adopt_content_min_size()
        self._fit_to_screen()

        # 导出期间需要一并锁定的「导出参数」控件（新增可编辑控件必须登记到这里）
        self.param_widgets = [
            self.page.repo_edit,
            self.page.out_edit,
            self.page.browse_btn,
            self.page.token_edit,
            self.page.show_token_check,
            self.page.remember_check,
            self.page.max_prs,
            self.page.max_issues,
            self.page.max_commits,
            self.page.max_tags,
            self.page.skip_details_check,
            self.page.include_contents_check,
            self.page.force_check,
            self.page.incremental_check,
            self.page.hub_check,
        ]

        # 主题必须**先**应用，再写日志：
        # LogPanel 是逐行按「写入当时」的主题取色，若先写日志再切深色，启动时那几行
        # （Mirror_export / 说明 / 分隔线）会留着浅色正文色 —— 深色主题下几乎看不见。
        self._theme_name = theme_manager.load_theme()
        theme_manager.apply_theme(self._theme_name)
        self._update_theme_tooltip()

        self._wire_signals()
        self._append_log("Mirror_export")
        self._append_log("选组合（或直接填字段后「另存为…」）→ 开始导出 → 拷贝输出目录到内网")
        self._append_log("-" * 48)
        self._load_defaults()

        self.timer = QTimer(self)
        self.timer.setInterval(80)
        self.timer.timeout.connect(self._poll)
        self.timer.start()

        # 系统主题变化（auto 模式下由系统切深浅色）时也要重刷日志颜色：
        # 日志是逐行设色的，不重刷会留下「深色底 + 浅色字」或反之的错配色。
        try:
            qconfig.themeChangedFinished.connect(self._on_theme_changed)
        except Exception:
            pass  # 旧版 qfluentwidgets 没有这个信号时静默跳过，不影响功能

    # ---------- 尺寸 ----------
    def _content_min_size(self) -> QSize:
        """内容真正需要的最小尺寸（含标题栏高度）。

        **量的是页面，不是窗口**：窗口那一层要经过 `QStackedWidget`，它的
        minimumSizeHint 有自己的缓存，改完内边距只 invalidate 页面时量到的还是旧值
        （实测紧凑档纹丝不动、恢复档也回不去）。页面高度 + 标题栏高度就是需求，
        `hBoxLayout` 的上边距正是标题栏高度。
        """
        page_hint = self.page.contentMinimumSize()
        return QSize(
            max(WINDOW_MIN_WIDTH, page_hint.width()),
            page_hint.height() + self.titleBar.height(),
        )

    def _adopt_content_min_size(self) -> None:
        """把「内容真正的最小尺寸」装进窗口最小尺寸。

        高度直接取内容、不多留一个像素 —— 多留就又留出「把卡片压扁」的空间。
        宽度取 `max(WINDOW_MIN_WIDTH, ...)`：Fluent 标题栏的最小化/关闭按钮是定宽的，
        比内容还窄时会被截掉。紧凑档切换后必须重调一次，因为内容尺寸变了。
        """
        size = self._content_min_size()
        self.setMinimumSize(size.width(), size.height())

    def _fit_to_screen(self) -> None:
        """按可用屏幕夹取窗口尺寸：小屏 / 高倍率下不超出屏幕，大屏保持设计尺寸。

        `max(min_h, ...)` 这层不能省：**最小尺寸优先于屏幕**。夹取不能把窗口压到内容
        最小高度以下，否则等于又把卡片压扁，与「去掉滚动区」的目的正好相反。
        屏幕真装不下时，宁可有几像素出屏（还能靠拖动看），也不要压扁内容。
        """
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()

        # 紧凑档判决：可用高度装不下内容最小高度时（典型 1366×768、1080p@150%），
        # 先收紧密度再夹取 —— 顺序不能反，否则夹取用的还是紧凑前的尺寸，
        # 而最小尺寸又压在紧凑后的内容上，两边会打架。
        if avail.height() < self._content_min_size().height():
            self.page.setCompact(True)
        self._adopt_content_min_size()

        min_w, min_h = self.minimumWidth(), self.minimumHeight()
        want_w = min(max(DESIGN_SIZE[0], min_w), max(min_w, int(avail.width() * 0.92)))
        want_h = min(max(DESIGN_SIZE[1], min_h), max(min_h, int(avail.height() * 0.92)))
        self.resize(want_w, want_h)
        # 居中偏上（1/4 而不是 1/2）：表单是自上而下读的，上方留白多了反而更醒目。
        # 但窗口比屏幕还大时「居中」会把左边与标题栏推到屏外（拖不回来），
        # 所以坐标再夹一次到可用区域的左上角 —— 宁可右下出屏，也要让标题栏可点。
        x = avail.x() + max(0, (avail.width() - want_w) // 2)
        y = avail.y() + max(0, (avail.height() - want_h) // 4)
        self.move(x, y)

    # ---------- 信号 ----------
    def _wire_signals(self) -> None:
        page = self.page
        page.profile_combo.currentIndexChanged.connect(self._on_profile_selected)
        for button, slot in zip(
            page.profile_btns,
            (self._save_profile, self._save_profile_as, self._rename_profile, self._delete_profile),
        ):
            button.clicked.connect(slot)
        page.browse_btn.clicked.connect(self._pick_out)
        page.clear_btn.clicked.connect(self._clear_token_cache)
        page.show_token_check.stateChanged.connect(self._toggle_token_visibility)
        page.theme_btn.clicked.connect(self._toggle_theme)
        page.run_btn.clicked.connect(self._start)
        page.check_btn.clicked.connect(self._check_full)
        page.stop_btn.clicked.connect(self._stop)
        page.open_btn.clicked.connect(self._open_out)
        # 日志右键菜单：面板只抛信号，动作在这里接线（面板不碰文件系统，便于单测）
        page.log.copyRequested.connect(self._copy_log)
        page.log.saveRequested.connect(self._save_log)
        page.log.clearRequested.connect(self._clear_log)
        # 键盘：Enter 开始导出（输入框里按 Enter 也算），Ctrl+L 清空日志
        self._install_shortcuts()

    def _install_shortcuts(self) -> None:
        """键盘快捷方式：Enter 导出 / Ctrl+Shift+L 清日志。

        用 QShortcut + WidgetWithChildrenShortcut 绑在本窗口上，避免全局热键影响其他程序。
        Enter 只在**没有打开对话框**时生效：QShortcut 天然只在窗口激活时触发，够用。
        """
        enter = QShortcut(QKeySequence(Qt.Key.Key_Return), self)
        enter.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        enter.activated.connect(self._start)
        self._shortcut_enter = enter

        # Ctrl+Shift+L 而不是 Ctrl+L：后者在输入框里是「选中行」的常见语义
        clear_log = QShortcut(QKeySequence("Ctrl+Shift+L"), self)
        clear_log.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        clear_log.activated.connect(self._clear_log)
        self._shortcut_clear_log = clear_log

    # ---------- 日志右键动作 ----------
    def _copy_log(self) -> None:
        text = self.page.log.to_plain_text()
        if not text.strip():
            NoticeBar.info("日志为空", "还没有可复制的内容", parent=self, duration=2000)
            return
        QApplication.clipboard().setText(text)
        NoticeBar.success("已复制", f"共 {len(text.splitlines())} 行日志已复制到剪贴板",
                          parent=self, duration=2000)

    def _save_log(self) -> None:
        text = self.page.log.to_plain_text()
        if not text.strip():
            NoticeBar.info("日志为空", "还没有可保存的内容", parent=self, duration=2000)
            return
        default_name = f"mirror-export-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
        path, _ = QFileDialog.getSaveFileName(
            self, "保存日志", str(EXE_DIR / default_name), "日志文件 (*.log);;文本文件 (*.txt);;所有文件 (*)"
        )
        if not path:
            return
        try:
            Path(path).write_text(text, encoding="utf-8")
        except Exception as e:
            self._warn("保存失败", f"日志写入失败：{e}")
            return
        self._append_log(f"[缓存] 日志已保存 → {path}")

    def _clear_log(self) -> None:
        """清空日志：机器行本来就不进日志框，这里只清人类可读日志。"""
        self.page.log.clear_log()
        self.page.status_label.setText("日志已清空")

    # ---------- 主题 ----------
    def _on_theme_changed(self) -> None:
        """主题（含跟随系统时的自动切换）变化后重刷日志着色。"""
        try:
            self.page.log.refresh_colors()
        except Exception:
            pass

    def _update_theme_tooltip(self) -> None:
        self.page.theme_btn.setToolTip(
            f"主题：{theme_manager.theme_label(self._theme_name)}（点击切换）"
        )

    def _toggle_theme(self) -> None:
        """在 跟随系统 → 浅色 → 深色 之间循环，并记住选择。"""
        self._theme_name = theme_manager.next_theme(self._theme_name)
        theme_manager.apply_theme(self._theme_name)
        theme_manager.save_theme(self._theme_name)
        self._update_theme_tooltip()
        # 已写进日志的颜色是逐行设置的，主题一变要整体重刷，否则深色底上留着浅色系颜色
        self.page.log.refresh_colors()
        self._append_log(f"界面主题已切换为「{theme_manager.theme_label(self._theme_name)}」")

    # ---------- 组合（仓库 + 输出目录 + Token + 选项） ----------
    def _apply_profile(self, p: dict) -> None:
        """把组合字段刷进控件。"""
        page = self.page
        page.repo_edit.setText(p.get("repo") or "")
        page.out_edit.setText(p.get("out") or "")
        page.max_prs.setValue(int(p.get("max_prs", 80)))
        page.max_issues.setValue(int(p.get("max_issues", 80)))
        page.max_commits.setValue(int(p.get("max_commits", 100)))
        page.max_tags.setValue(int(p.get("max_tags", 50)))
        page.skip_details_check.setChecked(bool(p.get("skip_details", False)))
        page.include_contents_check.setChecked(bool(p.get("include_contents", True)))
        page.force_check.setChecked(bool(p.get("force", True)))
        page.incremental_check.setChecked(bool(p.get("incremental", True)))
        page.hub_check.setChecked(bool(p.get("hub", False)))
        # Token：按「显示明文」决定显示掩码还是明文
        self._set_token_field(p.get("token") or "")
        # 换机器 / 换 Windows 用户后 DPAPI 解不开：Token 会为空，但其它字段照常。
        # 这里提示一次，免得用户以为「组合坏了」——他不是，只是要重填 Token。
        if p.get("token_needs_refill"):
            self._append_log(
                f"[warn] 组合「{p.get('name') or ''}」的 Token 无法在本机解密"
                "（缓存来自另一台机器或另一个 Windows 账户），请重新填写")

    def _set_token_field(self, token: str) -> None:
        """把 Token 写进输入框；掩码显示时用 mask_token，真值仍保存在 _token_plain。"""
        token = (token or "").strip()
        self._token_plain = token
        show = self.page.show_token_check.isChecked()
        self.page.token_edit.setText(token if show else (mask_token(token) if token else ""))

    def _token_field_text(self) -> str:
        return self.page.token_edit.text().strip()

    def _resolve_token(self, raw: str) -> str:
        """解析 Token 输入框内容。

        掩码显示时输入框里是 mask_token 的结果，真值存在 _token_plain；
        只要输入框内容与掩码一致，就返回真值（用户没改过）。
        """
        raw = (raw or "").strip()
        plain = (self._token_plain or "").strip()
        if plain and raw == mask_token(plain):
            return plain
        return raw

    def _capture_profile(self, name: str) -> dict:
        """把当前控件值收成一个组合。"""
        page = self.page
        return {
            "name": name,
            "repo": page.repo_edit.text().strip().strip("/"),
            "out": page.out_edit.text().strip(),
            "token": self._resolve_token(self._token_field_text()),
            "max_prs": int(page.max_prs.value()),
            "max_issues": int(page.max_issues.value()),
            "max_commits": int(page.max_commits.value()),
            "max_tags": int(page.max_tags.value()),
            "skip_details": bool(page.skip_details_check.isChecked()),
            "include_contents": bool(page.include_contents_check.isChecked()),
            "force": bool(page.force_check.isChecked()),
            "incremental": bool(page.incremental_check.isChecked()),
            "hub": bool(page.hub_check.isChecked()),
        }

    def _profile_for_save(self, name: str) -> dict:
        """收当前控件为组合。

        Token 栏解析为空时保留该组合已存的 Token：掩码显示下用户不动它就是「没改」，
        若因此把真值覆盖成空串会丢 Token。要彻底清掉本机 Token 请用「清除缓存」。
        """
        snap = self._capture_profile(name)
        if not snap["token"]:
            old = get_profile(name) or {}
            snap["token"] = (old.get("token") or "").strip()
        return snap

    def _refresh_profile_choices(self, keep_current: str | None = None, apply: bool = False) -> None:
        """下拉列出全部组合：名称 · 仓库。

        apply=True 时把最终选中的组合刷进控件（删除/重命名后保持界面一致）。
        """
        labels: list[str] = []
        self._profile_names = {}
        for p in list_profiles():
            name = p.get("name") or ""
            repo = p.get("repo") or "(未设仓库)"
            label = f"{name}  ·  {repo}"
            base, n = label, 2
            while label in self._profile_names:
                label = f"{base} ({n})"
                n += 1
            self._profile_names[label] = name
            labels.append(label)

        combo = self.page.profile_combo
        selected = ""
        self._loading_profile = True
        try:
            combo.clear()
            combo.addItems(labels)
            if keep_current:
                for label, name in self._profile_names.items():
                    if name == keep_current:
                        combo.setCurrentText(label)
                        selected = name
                        break
            if not selected:
                # 没有指定保留项（如删除后）：跟随 active_profile() 的最近使用回落，
                # 与下次启动加载的组合保持一致，而不是简单取文件里第一条
                act = active_profile() or {}
                act_name = act.get("name") or ""
                for label, name in self._profile_names.items():
                    if name == act_name:
                        combo.setCurrentText(label)
                        selected = name
                        break
            if not selected and labels:
                combo.setCurrentIndex(0)
                selected = self._profile_names.get(combo.currentText(), "")
        finally:
            self._loading_profile = False

        self._selected_profile = selected
        if apply:
            p = get_profile(selected) if selected else None
            if p:
                self._apply_profile(p)
                self._append_log(f"已切换到组合「{selected}」")
            else:
                # 一个组合都不剩：回到内置默认值
                self._apply_profile(dict(DEFAULT_PROFILE, name=""))

    def _current_profile_name(self) -> str:
        return self._profile_names.get(self.page.profile_combo.currentText(), "")

    def _on_profile_selected(self, _index: int = 0) -> None:
        if self._loading_profile:
            return
        name = self._current_profile_name()
        if not name:
            return
        self._selected_profile = name
        p = get_profile(name)
        if not p:
            return
        self._apply_profile(p)
        self._append_log(f"已切换到组合「{name}」→ {p.get('repo') or '(未设仓库)'}")

    def _save_profile(self) -> None:
        name = self._current_profile_name()
        if not name:
            self._save_profile_as()
            return
        try:
            upsert_profile(self._profile_for_save(name))
        except Exception as e:
            self._warn("保存失败", str(e))
            return
        self._refresh_profile_choices(keep_current=name)
        self._append_log(f"已保存组合「{name}」")

    def _save_profile_as(self) -> None:
        name = self._ask_text("另存为组合", "组合名称：", placeholder="例如 A项目-产品库")
        if name is None or not name:
            return
        if get_profile(name):
            if not self._confirm("确认", f"组合「{name}」已存在，覆盖？"):
                return
        elif not self.page.repo_edit.text().strip():
            self._warn("参数不完整", "仓库格式应为 owner/name，例如 octocat/hello-world")
            return
        try:
            upsert_profile(self._profile_for_save(name))
        except Exception as e:
            self._warn("保存失败", str(e))
            return
        self._refresh_profile_choices(keep_current=name)
        self._append_log(f"已新建组合「{name}」")

    def _rename_profile(self) -> None:
        name = self._current_profile_name()
        if not name:
            return
        new = self._ask_text("重命名组合", "新名称：", text=name)
        if new is None or not new or new == name:
            return
        try:
            rename_profile(name, new)
        except Exception as e:
            self._warn("重命名失败", str(e))
            return
        self._refresh_profile_choices(keep_current=new, apply=True)
        self._append_log(f"组合「{name}」已重命名为「{new}」")

    def _delete_profile(self) -> None:
        name = self._current_profile_name()
        if not name:
            return
        if not self._confirm("确认", f"删除组合「{name}」？\n（该组合保存的 Token 也会一并删除）"):
            return
        delete_profile(name)
        self._refresh_profile_choices(apply=True)
        if not list_profiles():
            self.page.status_label.setText(ExportPage.IDLE_NO_PROFILE_TEXT)
        self._append_log(f"已删除组合「{name}」")

    def _load_defaults(self) -> None:
        profiles = list_profiles()
        p = active_profile()
        if p:
            self._apply_profile(p)
        self._refresh_profile_choices(keep_current=p.get("name") if p else "")
        self.page.status_label.setText(
            ExportPage.IDLE_TEXT if p else ExportPage.IDLE_NO_PROFILE_TEXT
        )
        if not p:
            # 全新使用：没有组合时用环境变量里的 Token 打个底
            env = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
            if env:
                self._set_token_field(env)
        if profiles:
            self._append_log(f"已加载组合「{(p or {}).get('name')}」（共 {len(profiles)} 个）")
        out = (p or {}).get("out") or ""
        if out and Path(out).exists():
            self._append_log(f"上次输出目录: {out}")
            self._append_log("默认增量导出：只拉有变化的 Commit / PR / Issue / README")

    def _toggle_token_visibility(self) -> None:
        """切换 Token 输入框的掩码/明文显示。"""
        cur = self._token_field_text()
        plain = (self._token_plain or "").strip()
        # 输入框内容与掩码不同 → 用户手改过，以输入框为准
        if plain and cur != mask_token(plain):
            plain = cur
        self._token_plain = plain
        show = self.page.show_token_check.isChecked()
        self.page.token_edit.setText(plain if show else (mask_token(plain) if plain else ""))

    def _clear_token_cache(self) -> None:
        if not self._confirm(
            "确认", "清除本机全部组合缓存？\n（仓库、输出目录、Token 与各选项都会被清空）"
        ):
            return
        try:
            if TOKEN_CACHE_FILE.exists():
                TOKEN_CACHE_FILE.unlink()
        except Exception:
            pass
        self._token_plain = ""
        self.page.token_edit.setText("")
        self._profile_names = {}
        self._selected_profile = ""
        self.page.profile_combo.clear()
        # 提示语承诺「仓库、输出目录、Token 与各选项都会被清空」，因此控件也要真的归位，
        # 否则用户以为清空了、实际界面仍留着旧值（此时点导出会拿残留参数跑一次）。
        try:
            self._apply_profile(dict(DEFAULT_PROFILE, name=""))
        except Exception:
            pass
        self._append_log("已清除本机组合缓存（仓库 / 输出目录 / Token / 数量上限 / 选项均已恢复默认）")
        self.page.status_label.setText(ExportPage.IDLE_NO_PROFILE_TEXT)

    # ---------- 输出目录 ----------
    def _pick_out(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "选择输出目录")
        if directory:
            self.page.out_edit.setText(directory)

    def _open_out(self) -> None:
        out = self.page.out_edit.text().strip()
        if out and Path(out).exists():
            os.startfile(out)  # type: ignore[attr-defined]

    def _open_check_report(self) -> None:
        """打开检查报告（优先 md，其次打开所在目录）。

        报告可能不存在（用户先撤了文件、或检查在中途被中断）：这时退回到
        「打开输出目录」，不给一个点了没反应的按钮。
        """
        report = self._last_check or {}
        md = (report.get("report_paths") or {}).get("md")
        if md and Path(md).is_file():
            os.startfile(md)  # type: ignore[attr-defined]
            return
        self._open_out()

    # ---------- 日志 / 进度 ----------
    def _append_log(self, s: str) -> None:
        self.page.log.append_line(s)
        self._run_log.append(s)

    def _apply_progress(self, payload: str) -> None:
        info = parse_progress(payload)
        if not info:
            return
        self.page.progress.apply_info(info)
        self.page.status_label.setText(info["status_text"])
        # 收到第一条进度 = 导出线程已经把 export() 跑起来了（入口的 reset_cancel 已执行过），
        # 此刻起中断请求才不会被清掉，按钮才敢放开（见 ActionBar.set_interrupt_ready）。
        self.page.action.set_interrupt_ready()

    def _poll(self) -> None:
        try:
            while True:
                line = self.q.get_nowait()
                if line == "__DONE__":
                    self._end_export()
                    self.page.progress.set_done()
                    self.page.action.set_running(False)
                    self.page.open_btn.setEnabled(True)
                    self._set_profile_btns_state(True)
                    # 导出期间组合按钮被禁用，不可能有并发保存，这里再刷一次下拉
                    self._refresh_profile_choices(keep_current=self._current_profile_name())
                    self.page.status_label.setText("导出完成")
                    QApplication.beep()
                    self._notify_success()
                elif line == "__CHECK_DONE__":
                    self._end_check()               # 先清标志再看 UI（已含 set_checking(False)）
                    self.page.progress.set_done()
                    self.page.open_btn.setEnabled(True)
                    self._notify_check_done()
                elif line == "__CHECK_STOPPED__":
                    # 检查中断：与导出中断同口径 —— 不报错、不算失败摘要
                    self._end_check()
                    self.page.progress.set_stopped()
                    self.page.open_btn.setEnabled(True)
                    self.page.status_label.setText("已中断检查 · 已写入的内容不会回滚，重跑会覆盖报告")
                    self._notify_check_stopped()
                elif line == "__CHECK_FAIL__":
                    self._end_check()
                    self.page.open_btn.setEnabled(True)
                    self.page.progress.set_failed()
                    reason = summarize_failure(self._check_log or self._run_log,
                                               fallback="检查失败，详见日志")
                    self.page.status_label.setText(f"检查失败：{reason}")
                    self._notify_check_failure(reason)
                elif line.startswith("__CHECK_REPORT__"):
                    self._on_check_report(line[len("__CHECK_REPORT__"):])
                elif line == "__STOPPED__":
                    # 用户中断：与失败**分开**处理——不弹错误条、不算失败摘要、
                    # 也不写组合快照（参数在导出期间本就锁定，来源是启动时的快照）。
                    self._end_export()
                    self.page.progress.set_stopped()
                    self.page.action.set_running(False)
                    self.page.open_btn.setEnabled(True)
                    self._set_profile_btns_state(True)
                    self._refresh_profile_choices(keep_current=self._current_profile_name())
                    self.page.status_label.setText("已中断 · 下次重新导出会走增量，已下载的资产会复用")
                    self._notify_stopped()
                elif line == "__FAIL__":
                    self._end_export()
                    self.page.action.set_running(False)
                    # 失败时也要放开「打开输出目录」：输出目录里往往已有部分产物，
                    # 用户需要进去看日志/半成品
                    self.page.open_btn.setEnabled(True)
                    self._set_profile_btns_state(True)
                    # 保留进度条当前位置，便于定位卡在哪一步
                    self.page.progress.set_failed()
                    reason = summarize_failure(self._run_log)
                    # 状态栏只放一句摘要（过长会挤掉后面的说明），完整信息在日志里
                    self.page.status_label.setText(f"导出失败：{reason}")
                    self._notify_failure(reason)
                elif line.startswith("__PROGRESS__"):
                    self._apply_progress(line[len("__PROGRESS__"):])
                else:
                    self._append_log(line)
                    # 只在本轮检查进行中收集：失败摘要只能取**本轮**日志
                    if self._checking:
                        self._check_log.append(line)
        except queue.Empty:
            pass

    # ---------- 完成/失败提示 ----------
    def _notify_success(self) -> None:
        """成功提示条：带「打开输出目录」按钮，省得再去操作栏点一次。"""
        NoticeBar.success(
            "导出完成",
            "可以把整个输出目录拷进内网，双击 index.html 浏览",
            parent=self, duration=6000,
            actions=[("打开输出目录", self._open_out)],
        )

    def _notify_failure(self, reason: str) -> None:
        """失败提示条：常驻到用户关掉（duration=-1），因为失败往往需要立刻处理。

        失败时也带「打开输出目录」：输出目录里通常已有半成品与日志，用户要进去看。
        """
        NoticeBar.error(
            "导出失败",
            reason,
            parent=self, duration=-1,
            actions=[("打开输出目录", self._open_out)],
        )

    def _notify_stopped(self) -> None:
        """中断提示条：warning 而非 error（用户主动的操作不是故障），自动消失。

        与失败条一样带「打开输出目录」：输出目录里通常已有半成品，
        用户往往要确认一下断在哪、拿到了什么。
        """
        NoticeBar.warning(
            "已中断导出",
            "本次导出已停止，没有做断点续传；重新导出会走增量，已下载的资产会复用",
            parent=self, duration=6000,
            actions=[("打开输出目录", self._open_out)],
        )

    # ---------- 参数 / 导出 ----------
    def _collect_args(self):
        page = self.page
        repo = page.repo_edit.text().strip().strip("/")
        if not repo or "/" not in repo:
            raise ValueError("仓库格式应为 owner/name，例如 octocat/hello-world")
        token = self._resolve_token(self._token_field_text())
        if not token:
            raise ValueError("请填写或选择 GitHub Token")
        out = page.out_edit.text().strip()
        if not out:
            out = str(EXE_DIR / f"gh-mirror-{repo.replace('/', '-')}")
            page.out_edit.setText(out)

        class NS:
            pass

        a = NS()
        a.repo = repo
        a.out = out
        a.token = token
        a.force = bool(page.force_check.isChecked())
        a.max_prs = int(page.max_prs.value())
        a.max_issues = int(page.max_issues.value())
        a.max_commits = int(page.max_commits.value())
        a.max_tags = int(page.max_tags.value())
        a.max_file_bytes = 400_000
        a.skip_details = bool(page.skip_details_check.isChecked())
        a.include_contents = bool(page.include_contents_check.isChecked())
        # diff 条数与本轮 Commit 窗口一致；缓存无限累积
        a.max_commit_diffs = 0 if a.skip_details else int(page.max_commits.value())
        a.no_assets = False
        a.incremental = bool(page.incremental_check.isChecked())
        a.hub_root = self._resolve_hub_root(out) if page.hub_check.isChecked() else None
        return a

    def _resolve_hub_root(self, out: str) -> str | None:
        """勾了「同时更新总览库」时，用输出目录的**上一层**作为总览库。

        返回 None 表示用户放弃（取消二次确认）。父目录看起来不像镜像库时
        先弹二次确认，避免把总览入口铺到完全不相干的位置。
        """
        out_path = Path(out).expanduser()
        # 相对路径按当前工作目录解析；export() 里也用同样的方式算相对名
        try:
            out_abs = out_path.resolve()
        except Exception:
            out_abs = out_path.absolute()
        parent = out_abs.parent

        looks_like_hub = (parent / "repos.js").exists() or (parent / "index.html").exists()
        # 目录可能无权枚举（只读盘 / 权限受限），枚举失败只当作「看起来不像」，
        # 不能因此把勾选整个作废
        has_sibling_mirror = False
        try:
            has_sibling_mirror = any(
                (p / "data" / "meta.js").exists()
                for p in parent.iterdir()
                if p.is_dir()
            )
        except OSError:
            has_sibling_mirror = False

        if not looks_like_hub and not has_sibling_mirror:
            ok = self._confirm(
                "总览库位置可能不对",
                f"将把总览入口建在：\n{parent}\n\n"
                "这个目录里没有 repos.js，也没有其它镜像包，"
                "看起来不像存放镜像的地方。\n\n仍然继续吗？",
            )
            if not ok:
                return None
        return str(parent)

    def _set_profile_btns_state(self, enabled: bool) -> None:
        """导出期间锁定组合区与全部导出参数控件。

        工作线程在启动时拍下快照、结束后把快照写回磁盘，因此导出中任何被改动的
        控件，其改动都会在写回时被静默吞掉（界面显示新值、缓存里仍是旧值）。
        这里统一锁住：组合下拉、四个组合按钮、「清除缓存」，以及所有导出参数字段。
        """
        for button in self.page.profile_btns:
            button.setEnabled(enabled)
        # 下拉在导出期间同样不可展开
        self.page.profile_combo.setEnabled(enabled)
        # 「清除缓存」会删掉缓存文件，导出中同样要锁住
        self.page.clear_btn.setEnabled(enabled)
        # 仓库 / 输出目录 / 浏览… / Token / 显示明文 / 记住到本机缓存
        # / 四个数量上限 / 四个选项开关
        for widget in self.param_widgets:
            widget.setEnabled(enabled)

    # ---------- 互斥判定 ----------
    def _busy_kind(self) -> str:
        """谁在占用工作线程：""（空闲）/ "export" / "check"。

        导出与检查抢同一个 `self.q`、同一个进度条、同一个取消位，必须互斥。

        **判定必须同时看标志位与线程存活**，只查一边都会留窗口期：

        - 只查 `is_alive()`（旧实现的做法）：工作线程已退出、但终态信号还在
          `self.q` 里没被 `_poll` 消费时，线程死了、控件却仍是锁定态。实测：
          这个 80ms 轮询窗口里按 Enter 会顶开第二个工作线程，随后 `_poll` 消费掉
          滞留的 `__DONE__`，界面被放回待机态 —— 而第二个导出正在跑。
        - 只查标志位：`_end_check()` 之后标志已清、线程可能还在 `finally` 收尾。

        返回字符串而不是 bool：调用方要按「谁在忙」给不同提示文案（见 `_notify_busy`），
        而「再算一遍是谁」必然写成第二份判据 —— P1-3 就是两侧各写一份判据造成的。
        """
        if self._exporting or (self.worker is not None and self.worker.is_alive()):
            return "export"
        if self._checking or (self.check_worker is not None and self.check_worker.is_alive()):
            return "check"
        return ""

    # ---------- 全量检查 ----------
    def _check_full(self) -> None:
        """「检查全量」：读现有镜像包，判断完整性，写 log/ 报告。

        与导出的关系：
        - **互斥**：两者抢同一个 `self.q` 与进度条，并发跑会互相覆盖状态
          （检查线程的终止信号会去恢复导出中的控件）；
        - **不锁参数控件**：检查只读 `--out` 这一个字段，改别的字段不影响它；
          但仍然锁住「开始导出」，否则用户能在检查中发起一次导出；
        - 终止信号独立（`__CHECK_*`），绝不与导出的 `__DONE__` 混用。
        """
        if fullcheck_mod is None:
            self._warn("错误", "未找到 fullcheck 模块，exe 打包可能不完整")
            return
        if export_mod is None:
            self._warn("错误", "未找到 export 模块，exe 打包可能不完整")
            return
        kind = self._busy_kind()
        if kind:
            self._notify_busy(kind)
            return

        page = self.page
        out = page.out_edit.text().strip()
        if not out:
            self._warn("参数不完整", "请先填写输出目录（指向要检查的镜像包）")
            return
        if not Path(out).expanduser().is_dir():
            self._warn("参数不完整", f"输出目录不存在：{out}\n检查只能针对已经导出的镜像包")
            return
        token = self._resolve_token(self._token_field_text())
        # Token 可以没有：检查支持离线模式（只查包自身空洞），联网段会自动降级成 unknown
        offline = not bool(token)

        class NS:
            pass

        a = NS()
        a.out = out
        a.token = token
        a.check_offline = offline
        a.repo = page.repo_edit.text().strip().strip("/")

        self.page.action.set_checking(True)
        self.page.open_btn.setEnabled(False)
        self.page.progress.set_starting()
        self.page.status_label.setText("正在检查镜像完整性…")
        self._check_log = []
        self._checking = True
        self._append_log("-" * 48)
        self._append_log(f"开始检查 {out}" + ("（未填 Token，离线模式）" if offline else ""))

        def run():
            old_out, old_err = sys.stdout, sys.stderr
            sys.stdout = sys.stderr = LogWriter(self.q)
            # 与导出线程同口径：必须兜住 BaseException（run() 里 sys.exit() 抛 SystemExit）
            finished = False
            try:
                report = fullcheck_mod.run(a)
                self.q.put("__CHECK_REPORT__" + json.dumps(report, ensure_ascii=False))
                self.q.put("__CHECK_DONE__")
                finished = True
            except export_mod.ExportCancelled:
                # 顺序与导出线程一致：ExportCancelled 继承 BaseException，
                # 这一支必须排在 BaseException 之前，否则中断会走成「检查失败」
                self.q.put("[中断] 已按请求中止检查")
                self.q.put("__CHECK_STOPPED__")
                finished = True
            except BaseException as e:  # noqa: BLE001 - 必须兜住 SystemExit
                if isinstance(e, SystemExit):
                    self.q.put(f"[错误] 检查中止（exit code {e.code}），详见上方日志")
                else:
                    self.q.put(f"[错误] {e}")
                    self.q.put(traceback.format_exc())
                self.q.put("__CHECK_FAIL__")
                finished = True
            finally:
                sys.stdout, sys.stderr = old_out, old_err
                if not finished:
                    try:
                        self.q.put("__CHECK_FAIL__")
                    except Exception:
                        pass

        self.check_worker = threading.Thread(target=run, daemon=True)
        try:
            self.check_worker.start()
        except BaseException:
            # 与导出侧同口径：标志是守卫的硬条件，线程起不来时必须退回待机，
            # 否则 `_checking` 永远为 True，「检查」与「导出」两个入口同时失效。
            self._checking = False
            self.page.action.set_checking(False)
            self.page.open_btn.setEnabled(True)
            self.page.progress.set_failed()
            self.page.status_label.setText("检查启动失败：无法创建后台线程")
            raise

    def _end_export(self) -> None:
        """导出收尾：清掉本轮标记（与 `_end_check()` 对称）。

        必须在导出侧三个终态分支（`__DONE__` / `__STOPPED__` / `__FAIL__`）的**第一行**
        调用，和检查侧 `_end_check()` 的位置完全对齐 —— 任何一条分支漏了，或放在会抛
        异常的 UI 调用之后，标志就清不掉、守卫会永远认为「还在导出」，用户只能重启。
        """
        self._exporting = False

    def _end_check(self) -> None:
        """检查收尾：清掉本轮标记并恢复控件。

        必须在检查侧三个终态分支（`__CHECK_DONE__` / `__CHECK_STOPPED__` /
        `__CHECK_FAIL__`）的**第一行**调用：`progress.set_*()` 这类 UI 调用有抛异常的可能
        （控件已销毁等），放在它后面就会漏清标志，进而把两个入口一起锁死。
        """
        self._checking = False
        self.page.action.set_checking(False)

    def _on_check_report(self, payload: str) -> None:
        """接收检查报告（线程只入队，界面状态在这里改）。"""
        try:
            self._last_check = json.loads(payload)
        except Exception:
            self._last_check = None

    def _stop_check(self) -> None:
        """中断检查：与导出共用同一个协作式取消位。"""
        if export_mod is None or not hasattr(export_mod, "request_cancel"):
            return
        if self.check_worker is None or not self.check_worker.is_alive():
            return
        export_mod.request_cancel()
        self.page.action.set_interrupting()
        self.page.status_label.setText("正在中断检查…")
        self._append_log("已请求中断检查，正在放弃当前步骤…")

    def _start(self) -> None:
        if export_mod is None:
            self._warn("错误", "未找到 export 模块，exe 打包可能不完整")
            return
        # 重入保护：导出/检查进行中再次触发「开始导出」（Enter 快捷键 / 按钮）会
        # 并发起第二个工作线程，两个 export() 同时写同一个输出目录。按钮在运行期间
        # 是禁用的，但 Enter 走 QShortcut，不受按钮禁用态约束，必须在这里挡一道。
        # 守卫必须与检查侧（`_check_full`）用同一个判据 —— 两侧各写一份正是 P1-3 的成因。
        kind = self._busy_kind()
        if kind:
            # 不静默 return：Enter 是隐式操作，按了没反应会被当成「卡住了」。
            self._notify_busy(kind)
            return
        try:
            args = self._collect_args()
        except Exception as e:
            self._warn("参数不完整", str(e))
            return

        self._exporting = True
        self.page.action.set_running(True)
        self.page.open_btn.setEnabled(False)
        self._set_profile_btns_state(False)
        # 清掉上一轮的残留值，四段信息各自归零占位
        self.page.progress.set_starting()
        self.page.status_label.setText("正在导出…")
        self._run_log = []  # 每轮重置，失败摘要只从本轮日志里挑
        self._append_log(f"开始导出 {args.repo} → {args.out}")

        # 导出前先记下当前控件对应的组合名与快照（工作线程不再碰界面）。
        # Token 解析为空时不取快照：既没得存，也避免把已存的 Token 覆盖成空串。
        profile_name = self._current_profile_name()
        snapshot = self._profile_for_save(profile_name) if profile_name else None
        if snapshot and not (snapshot.get("token") or "").strip():
            snapshot = None
        remember = bool(self.page.remember_check.isChecked())

        def run():
            old_out, old_err = sys.stdout, sys.stderr
            sys.stdout = sys.stderr = LogWriter(self.q)
            # 终止信号必须「必达」：export() 在参数校验失败时会 sys.exit()，
            # 抛出的是 SystemExit（BaseException 子类），`except Exception` 接不住，
            # 会让 __DONE__ / __FAIL__ 都不入队 → 界面永远停在「导出中…」、
            # 所有按钮与参数控件永久禁用，只能重启程序。
            # 因此这里用 BaseException 兜底，并在 finally 里再补一次（防重复入队）。
            finished = False
            try:
                export_mod.export(args)
                # 导出成功：仓库/输出目录/Token/选项整体写回该组合。
                # 此时组合按钮已被禁用，不存在并发保存，快照不会被别人的修改顶掉。
                if remember and snapshot:
                    try:
                        upsert_profile(snapshot)
                        self.q.put(f"[缓存] 组合「{profile_name}」已保存 → {TOKEN_CACHE_FILE.name}")
                    except Exception as e:
                        # 写盘失败（目录只读 / 磁盘满 / 被杀软锁）必须明确告知，
                        # 不能让用户以为参数已持久化
                        self.q.put(f"[缓存] 组合「{profile_name}」保存失败：{e}")
                        self.q.put("[缓存] 参数仅本次有效，重启后会丢失；请检查程序所在目录是否可写")
                elif remember:
                    self.q.put("[缓存] 当前未选组合，未保存；可点「另存为…」建一个")
                self.q.put("__DONE__")
                finished = True
            except export_mod.ExportCancelled:
                # 用户中断：正常收尾，**不报错也不写组合快照**。
                # 注意顺序：ExportCancelled 继承 BaseException，这个分支必须排在
                # `except BaseException` 之前，否则中断会被当成导出失败（弹错误条 + traceback）。
                self.q.put("[中断] 已按请求中止导出")
                self.q.put("__STOPPED__")
                finished = True
            except BaseException as e:  # noqa: BLE001 - 必须兜住 SystemExit
                # SystemExit 的 str() 为空，补一句可读说明，便于定位
                if isinstance(e, SystemExit):
                    self.q.put(f"[错误] 导出中止（exit code {e.code}），详见上方日志")
                else:
                    self.q.put(f"[错误] {e}")
                self.q.put(traceback.format_exc())
                self.q.put("__FAIL__")
                finished = True
            finally:
                sys.stdout, sys.stderr = old_out, old_err
                # 极端兜底：若上面的分支因故没发终止信号，这里补发，保证界面能恢复
                if not finished:
                    try:
                        self.q.put("__FAIL__")
                    except Exception:
                        pass

        self.worker = threading.Thread(target=run, daemon=True)
        try:
            self.worker.start()
        except BaseException:
            # 线程起不来（句柄耗尽 / 被杀软拦截 / 资源受限）：必须把本轮标记与控件
            # 一起退回待机。**标志是守卫的硬条件**，留成 True 就再也清不掉 ——
            # `__DONE__` 永远不会来，用户按 Enter 只会看到「正在导出」，
            # 只能重启程序。改动前只查 `worker.is_alive()`，此时为 False 尚可重试，
            # 所以这一支是引入 `_exporting` 之后必须自己兜住的。
            self._exporting = False
            self.page.action.set_running(False)
            self.page.open_btn.setEnabled(True)
            self._set_profile_btns_state(True)
            self.page.progress.set_failed()
            self.page.status_label.setText("导出启动失败：无法创建后台线程")
            raise

    def _stop(self) -> None:
        """「中断」：请求协作式中断，导出/检查线程在下一个检查点退出。

        **不做强杀**：export.py 只在检查点退出。在途的网络请求会被直接放弃
        （见 export._io_call），所以点下去通常 0.2 秒内就回待机，不需要等请求跑完。

        导出与检查共用同一个取消位（`export.request_cancel()`），这里按「谁在跑」
        分派到各自的收尾提示上。
        """
        if export_mod is None or not hasattr(export_mod, "request_cancel"):
            return
        if self.check_worker is not None and self.check_worker.is_alive():
            self._stop_check()
            return
        if self.worker is None or not self.worker.is_alive():
            return
        export_mod.request_cancel()
        self.page.action.set_interrupting()
        self.page.status_label.setText("正在中断…")
        self._append_log("已请求中断，正在放弃当前步骤…")

    def _notify_busy(self, kind: str) -> None:
        """「正在忙」提示条：**同一时刻只留一条**。

        Enter 的 QShortcut 开着自动重复（实测 `autoRepeat() == True`，Qt 默认值），
        按住不放会连续触发 `activated`。每条提示活 2 秒，不收敛的话按住一会儿就叠出
        一摞卡片，把日志区顶下去。所以这里记住上一次那条，重复触发先关掉。
        """
        text = {
            "export": "正在导出，等它结束再操作",
            "check": "正在检查，等它结束再导出",
        }.get(kind, "已有任务在进行")
        old = self._busy_bar
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        self._busy_bar = NoticeBar.info("正在忙", text, parent=self, duration=2000)

    def _notify_check_failure(self, reason: str) -> None:
        """检查失败提示条：**不能复用 `_notify_failure()`**。

        那条的标题写死「导出失败」，用户点的是「检查全量」，弹出来却说导出失败
        （实测旧代码就是如此），与状态栏同一时刻写的「检查失败：…」直接矛盾。
        常驻（duration=-1）：失败需要用户立刻处理。
        """
        NoticeBar.error("检查失败", reason, parent=self, duration=-1,
                        actions=[("打开输出目录", self._open_out)])

    def _notify_check_stopped(self) -> None:
        """检查中断提示条：与 `_notify_stopped()` 分开，文案不同。

        检查**没有**「断点续传」这回事，也不会「复用已下载的资产」—— 那两句是导出的
        语义，照抄过来会让用户以为重跑检查能接着上次跑。检查重跑是整轮重来、覆盖报告。
        """
        NoticeBar.warning(
            "已中断检查",
            "本次检查已停止，报告可能不完整；重跑会覆盖 log/full-check.json 与 .md",
            parent=self, duration=6000,
            actions=[("打开输出目录", self._open_out)],
        )

    def _notify_check_done(self) -> None:
        """检查完成提示条：**与导出完成/失败/中断同一条卡片**（`NoticeBar`）。

        文案不在界面里另拼一份：`fullcheck.brief()` 是唯一来源（写进报告存档的
        也是它），界面只按 `level` 选颜色。

        统一后的口径：顶部提示一律走 `NoticeBar.show()`（自绘卡片、逐像素折行、
        顶部居中堆叠），**不要再直接用 qfluentwidgets 的 `InfoBar`** —— 它按
        「字符数」估宽，中英混排必定低估，长句会折成比窗口还宽的一条。

        颜色语义（别混，否则用户会把「不知道」当成「有问题」）：
        - warn（有漏）→ 黄，两句话：漏了什么 / 建议把什么设到多少；
        - info（判不了）→ 蓝；
        - success（没漏）→ 绿，一句话。
        """
        report = self._last_check or {}
        # 报告是线程经队列送来的；极端情况下（被中断）可能没有 brief，兜一句
        brief = report.get("brief") or {}
        lines = brief.get("lines") or ["检查已结束，详见报告。"]
        level = brief.get("level") or "info"
        text = "\n".join(lines)

        title = {"warn": "检查完成 · 镜像不完整",
                 "success": "检查完成 · 镜像完整"}.get(level, "检查完成 · 部分无法判断")
        # 有漏时必须常驻（duration=-1）：那两句话就是用户下一步要做的动作
        duration = -1 if level == "warn" else (6000 if level == "success" else 8000)
        NoticeBar.show(level, title, text, parent=self, duration=duration,
                       actions=[("打开报告", self._open_check_report)])

        # 状态栏只放第一句（第二句在提示条与日志里，状态栏放两行会被挤掉）
        self.page.status_label.setText(f"检查完成 · {lines[0]}")

    # ---------- 对话框 ----------
    def _ask_text(self, title: str, label: str, text: str = "", placeholder: str = "") -> str | None:
        dialog = TextInputDialog(title, label, text, placeholder, self)
        if not dialog.exec():
            return None
        return dialog.value()

    def _confirm(self, title: str, content: str) -> bool:
        box = MessageBox(title, content, self)
        box.yesButton.setText("确定")
        box.cancelButton.setText("取消")
        return bool(box.exec())

    def _warn(self, title: str, content: str) -> None:
        """提示框：与 Tk 版 `messagebox.showwarning` 等价（模态、必须点掉）。"""
        box = MessageBox(title, content, self)
        box.yesButton.setText("知道了")
        box.hideCancelButton()
        box.exec()
