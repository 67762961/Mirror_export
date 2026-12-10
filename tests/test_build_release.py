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
APP_GUI = ROOT / "app_gui.py"
BUILD_EXE = ROOT / "build_exe.py"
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


class FindSecretsTest(unittest.TestCase):
    """清理后的复核：凭据文件不得随产物外发。"""

    def test_finds_both_cache_names(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "gh_token_cache.json").write_text("x", encoding="utf-8")
            (d / "gh_token_cache.json.bad").write_text("y", encoding="utf-8")
            self.assertEqual(sorted(build_exe._find_secrets(d)),
                             ["gh_token_cache.json", "gh_token_cache.json.bad"])

    def test_empty_after_purge(self):
        """清理过之后复核必须为空 —— 这是 main() 放行的依据。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "gh_token_cache.json").write_text("x", encoding="utf-8")
            build_exe._purge_token_cache(d)
            self.assertEqual(build_exe._find_secrets(d), [])

    def test_reports_leftover_directory(self):
        """删不掉的同名目录也要被如实报出，不能因为「不是文件」就当没事。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "gh_token_cache.json").mkdir()
            self.assertEqual(build_exe._find_secrets(d), ["gh_token_cache.json"])

    def test_absent_is_clean(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(build_exe._find_secrets(Path(td)), [])


class DistMkdirTest(unittest.TestCase):
    """多级不存在的产物目录必须能建出来（MIRROR_DIST_DIR 可指向多级路径）。"""

    def test_mkdir_parents(self):
        with tempfile.TemporaryDirectory() as td:
            deep = Path(td) / "a" / "b" / "c"
            # 与 build_exe.main() 里那句同形；缺 parents=True 会 FileNotFoundError
            deep.mkdir(parents=True, exist_ok=True)
            self.assertTrue(deep.is_dir())

    def test_source_uses_parents_true(self):
        """钉住 `main()` 里那句 `DIST.mkdir(parents=True, exist_ok=True)`。

        只测 `Path.mkdir` 自身的行为没有意义（它本来就支持 parents），
        必须断言**源码里真的传了 parents**，否则这条用例在修复前也是绿的。
        """
        text = BUILD_EXE.read_text(encoding="utf-8")
        self.assertRegex(
            text, r"DIST\.mkdir\(parents=True,\s*exist_ok=True\)",
            "build_exe.py 的 DIST.mkdir 必须带 parents=True")


class HiddenImportTest(unittest.TestCase):
    """`--hidden-import` 清单的文本断言。

    为什么不再真打包来验：`fullcheck` 与 7 个 `ui.*` 靠静态 import 被发现，
    而它们的 import 都被 `try/except` 包成「可缺省」——将来改成
    `importlib.import_module` 就会**静默漏包**（不报错，只在用户点
    「检查全量」时丢功能）。纯文本断言不依赖 PyInstaller，能拦住 90% 的漏写。
    """

    REQUIRED = (
        "export", "gui_core", "fullcheck",
        "ui", "ui.window", "ui.panels", "ui.widgets",
        "ui.theme", "ui.theme_manager", "ui.icons",
        "win32crypt",
    )

    def _hidden_imports(self) -> set:
        text = BUILD_EXE.read_text(encoding="utf-8")
        # 匹配形如 `"--hidden-import", "ui.window",` 的成对字面量
        return set(re.findall(r'"--hidden-import"\s*,\s*"([^"]+)"', text))

    def test_all_required_hidden_imports_present(self):
        got = self._hidden_imports()
        missing = [m for m in self.REQUIRED if m not in got]
        self.assertEqual(missing, [], f"build_exe.py 漏了 --hidden-import：{missing}")

    def test_win32crypt_still_declared(self):
        """DPAPI 加密 Token 依赖 win32crypt；pywin32 只打进被 import 的子模块。"""
        self.assertIn("win32crypt", self._hidden_imports())

    def test_viewer_packed_as_data(self):
        """viewer/ 必须整目录进包，否则内网打开查看器直接报错。"""
        text = BUILD_EXE.read_text(encoding="utf-8")
        self.assertRegex(text, r'"--add-data"\s*,\s*f"\{ROOT / \'viewer\'')
        self.assertTrue((ROOT / "viewer" / "index.html").is_file())

    def test_version_flag_declared_in_both_entries(self):
        """--version 两个入口都要有：CLI 用 argparse，GUI 在 QApplication 之前短路。"""
        self.assertIn('"--version"', EXPORT_PY.read_text(encoding="utf-8"))
        self.assertIn('"--version"', APP_GUI.read_text(encoding="utf-8"))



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
