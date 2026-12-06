# -*- coding: utf-8 -*-
"""组合缓存的位置：exe 同目录优先，不可写时回落用户配置目录。

守的契约（改 `gui_core.data_dir()` / `_dir_writable()` / `_appdata_dir()` 前先读）：

1. **可写就放 exe 同目录**——便携部署（拷 U 盘、拷到另一台机器）是这个工具的
   核心场景之一，缓存跟着 exe 走才符合直觉。
2. **不可写就回落 `%LOCALAPPDATA%\\Mirror_export`**——Program Files、只读 U 盘
   下固定写同目录等于「每次重启配置全丢」。
3. **可写性必须真的写一次探针**，不能用 `os.access`：Windows 上它对目录的判断
   受只读属性 / 继承 ACL / UAC 虚拟化影响，在最需要判准的场景反而会说谎。
4. **探针不留残留**：探测失败时也要把 `.mirror_write_probe` 清掉。

全部离线，不写项目目录（探针都在临时目录里做）。
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import gui_core  # noqa: E402


class DataDirTest(unittest.TestCase):
    """两级回落与探针清理。"""

    def test_data_dir_prefers_exe_dir_when_writable(self):
        """同目录可写 → 就用它，不回落。"""
        with tempfile.TemporaryDirectory() as td:
            here = Path(td)
            orig_exe = gui_core.exe_dir
            gui_core.exe_dir = lambda: here
            try:
                self.assertEqual(gui_core.data_dir(), here)
            finally:
                gui_core.exe_dir = orig_exe

    def test_data_dir_falls_back_when_not_writable(self):
        """同目录不可写 → 回落用户配置目录。"""
        with tempfile.TemporaryDirectory() as td:
            here = Path(td)
            orig_exe = gui_core.exe_dir
            orig_writable = gui_core._dir_writable
            gui_core.exe_dir = lambda: here
            gui_core._dir_writable = lambda d: False
            try:
                got = gui_core.data_dir()
                self.assertNotEqual(got, here, "不可写时不能还用同目录")
                # 落在用户配置目录下，且不是项目目录
                self.assertIn("Mirror_export", str(got))
                self.assertNotEqual(got, gui_core._appdata_dir().parent,
                                    "不能退到配置目录的父层")
            finally:
                gui_core.exe_dir = orig_exe
                gui_core._dir_writable = orig_writable

    def test_appdata_dir_uses_local_appdata_on_windows(self):
        """Windows 上用 %LOCALAPPDATA%\\Mirror_export（不是 Roaming）。"""
        if sys.platform != "win32":
            self.skipTest("只在 Windows 上验 LOCALAPPDATA 分支")
        base = os.environ.get("LOCALAPPDATA") or ""
        if not base:
            self.skipTest("本机没有 LOCALAPPDATA")
        self.assertEqual(gui_core._appdata_dir(), Path(base) / "Mirror_export")

    def test_appdata_dir_falls_back_to_home_without_localappdata(self):
        """非 Windows（或无 LOCALAPPDATA）时退到 ~/.mirror_export。"""
        orig_plat = sys.platform
        orig_env = os.environ.pop("LOCALAPPDATA", None)
        try:
            sys.platform = "linux"
            self.assertEqual(gui_core._appdata_dir(),
                             Path.home() / ".mirror_export")
        finally:
            sys.platform = orig_plat
            if orig_env is not None:
                os.environ["LOCALAPPDATA"] = orig_env

    def test_probe_file_is_cleaned(self):
        """探测成功后目录里不残留 .mirror_write_probe。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "sub"
            self.assertTrue(gui_core._dir_writable(d))
            self.assertFalse((d / ".mirror_write_probe").exists(),
                             "探针文件必须删掉，不能留在目录里")

    def test_dir_writable_is_false_for_unwritable_dir(self):
        """真的写不进去时返回 False（而不是靠 os.access 猜）。"""
        with tempfile.TemporaryDirectory() as td:
            blocker = Path(td) / "not_a_dir"
            blocker.write_text("x", encoding="utf-8")
            # 把「目录」指向一个已存在的**文件**，mkdir 必然失败
            self.assertFalse(gui_core._dir_writable(blocker))


if __name__ == "__main__":
    unittest.main()
