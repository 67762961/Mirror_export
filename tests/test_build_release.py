# -*- coding: utf-8 -*-
"""打包与发版卫生：版本号单一来源、版本资源、产物目录清理、gitignore。

守的契约（改 `export.VERSION` / `build_exe._write_version_file` /
`build_exe._purge_token_cache` / `.gitignore` 前先读）：

1. **版本号只有一个来源**（`export.VERSION`），三处 User-Agent 都从它读，
   不允许再出现硬编码的 `Mirror_export/1.0`。
2. **版本资源是四元组**：PyInstaller 的 `filevers` / `prodvers` 不给四元组会
   在打包时结构报错，`1.3.0` 必须补成 `(1, 3, 0, 0)`。
3. **产物目录清理只在成功分支执行**：`_purge_token_cache` 本身是纯函数，
   但调用位置必须在 `exe.exists()` 确认之后——放在 `run(args)` 后面会在
   PyInstaller 失败时把用户本机的组合缓存白删了。
4. **凭据文件不得随产物外发**：`_purge_token_cache` 逐文件尽力清理（走
   `remove_locked_artifact`，Windows 上文件被占用时 unlink 会 `PermissionError`
   而 rename 通常能成功），清理后由 `_find_secrets` 复核；`main()` 只要发现
   残留就返回非 0 —— Token 虽是 DPAPI 密文，文件里的内网仓库名与 out 路径是明文。
5. **gitignore 覆盖临时产物**：`.dsh-scratch/`、`.tmp_maincheck/`、
   `*.actual.png`、`*.log`、`.pytest_cache/` 都不该进仓库。

全部离线，只写临时目录。
"""

import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import build_exe  # noqa: E402
import export  # noqa: E402

EXPORT_PY = ROOT / "export.py"
GITIGNORE = ROOT / ".gitignore"


class VersionSingleSourceTest(unittest.TestCase):
    """版本号唯一来源。"""

    def test_version_constant_exists(self):
        self.assertTrue(hasattr(export, "VERSION"), "export 必须有 VERSION 常量")
        self.assertRegex(str(export.VERSION), r"^\d+\.\d+\.\d+$",
                         "版本号应是 x.y.z 形式")

    def test_no_hardcoded_old_user_agent(self):
        """源码里不许再有硬编码的旧 User-Agent。"""
        text = EXPORT_PY.read_text(encoding="utf-8")
        self.assertNotIn("Mirror_export/1.0", text,
                         "User-Agent 必须从 VERSION 拼，不能再硬编码")

    def test_user_agent_sites_use_version(self):
        """三处 User-Agent 都引用 VERSION（http_get / graphql_post / fetch_image_bytes）。"""
        text = EXPORT_PY.read_text(encoding="utf-8")
        hits = text.count('"User-Agent": f"Mirror_export/{VERSION}"')
        self.assertEqual(hits, 3, f"应有 3 处引用 VERSION，实际 {hits} 处")

    def test_build_reads_same_constant(self):
        """打包脚本读的必须是 export.VERSION，不能有第二份常量。"""
        self.assertEqual(build_exe._version(), export.VERSION)


class VersionFileTest(unittest.TestCase):
    """PyInstaller 版本资源脚本的生成。"""

    def test_version_file_is_generated(self):
        with tempfile.TemporaryDirectory() as td:
            p = build_exe._write_version_file(Path(td), "1.3.0")
            self.assertTrue(p.exists())
            text = p.read_text(encoding="utf-8")
            self.assertIn("VSVersionInfo", text)
            self.assertIn("filevers=(1, 3, 0, 0)", text)
            self.assertIn("StringStruct('FileVersion', '1.3.0')", text)
            self.assertIn("StringStruct('ProductVersion', '1.3.0')", text)

    def test_version_file_pads_missing_parts(self):
        """两段版本号也要补成四元组，否则打包会结构报错。"""
        with tempfile.TemporaryDirectory() as td:
            p = build_exe._write_version_file(Path(td), "2.0")
            self.assertIn("filevers=(2, 0, 0, 0)", p.read_text(encoding="utf-8"))

    def test_version_file_accepts_four_parts(self):
        with tempfile.TemporaryDirectory() as td:
            p = build_exe._write_version_file(Path(td), "1.2.3.4")
            self.assertIn("filevers=(1, 2, 3, 4)", p.read_text(encoding="utf-8"))

    def test_version_file_parsed_by_pyinstaller(self):
        """用 PyInstaller 自己的解析器验一遍，避免格式漂移。"""
        try:
            from PyInstaller.utils.win32.versioninfo import (
                load_version_info_from_text_file,
            )
        except Exception:  # pragma: no cover - 没装 PyInstaller
            self.skipTest("没有 PyInstaller，跳过格式校验")
        with tempfile.TemporaryDirectory() as td:
            p = build_exe._write_version_file(Path(td), "1.3.0")
            obj = load_version_info_from_text_file(str(p))
            self.assertEqual(type(obj).__name__, "VSVersionInfo")


class PurgeTokenCacheTest(unittest.TestCase):
    """产物目录清理。"""

    def test_purge_removes_token_cache(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "gh_token_cache.json").write_text("x", encoding="utf-8")
            (d / "gh_token_cache.json.bad").write_text("y", encoding="utf-8")
            removed = build_exe._purge_token_cache(d)
            self.assertEqual(sorted(removed),
                             ["gh_token_cache.json", "gh_token_cache.json.bad"])
            self.assertFalse((d / "gh_token_cache.json").exists())
            self.assertFalse((d / "gh_token_cache.json.bad").exists())

    def test_purge_keeps_exe(self):
        """只删缓存，产物本身不能动。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "Mirror_export.exe").write_bytes(b"MZ")
            (d / "gh_token_cache.json").write_text("x", encoding="utf-8")
            build_exe._purge_token_cache(d)
            self.assertTrue((d / "Mirror_export.exe").exists())

    def test_purge_is_noop_when_absent(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(build_exe._purge_token_cache(Path(td)), [])

    def test_purge_survives_undeletable_path(self):
        """同名路径是目录（unlink 失败）时不抛，只跳过。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "gh_token_cache.json").mkdir()
            self.assertEqual(build_exe._purge_token_cache(d), [])


class GitignoreTest(unittest.TestCase):
    """临时产物不该进仓库。"""

    REQUIRED = (
        ".dsh-scratch/",
        ".tmp_maincheck/",
        "*.actual.png",
        "*.log",
        ".pytest_cache/",
    )

    def test_gitignore_covers_temp_artifacts(self):
        text = GITIGNORE.read_text(encoding="utf-8")
        lines = {ln.strip() for ln in text.splitlines()}
        missing = [p for p in self.REQUIRED if p not in lines]
        self.assertEqual(missing, [], f".gitignore 漏了：{missing}")

    def test_gitignore_still_ignores_token_cache(self):
        """本次改动不能把原有的保护项弄丢。"""
        text = GITIGNORE.read_text(encoding="utf-8")
        self.assertIn("gh_token_cache.json", text)
        self.assertIn("dist/", text)


if __name__ == "__main__":
    unittest.main()
