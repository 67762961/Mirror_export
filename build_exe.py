# Build Mirror_export.exe via PyInstaller
# Usage: python build_exe.py            （也可用 .build-venv\Scripts\python.exe）
#
# 打包要点（改之前先读 ARCHITECTURE.md「打包与运行」）：
# 1. 界面已改用 PyQt6 + PyQt6-Fluent-Widgets，**必须先做依赖自检**：缺包时直接报错，
#    否则会打出一个「双击就闪退」的 exe，用户完全看不出原因。
# 2. 必须排除用不到的重依赖（numpy / scipy / PIL / cv2 / QtQuick / QtQml 等）：
#    qfluentwidgets 的毛玻璃模块 `common/image_utils.py` 顶层 import numpy + PIL + scipy，
#    PyInstaller 静态分析会顺着把它全打进去 —— 实测多出约 59 MB，而我们默认用 Mica、
#    根本不用毛玻璃（缺包时它自己有 try/except 兜底退化）。
# 3. **必须保留 pywin32（win32com）**：qframelesswindow 的无边框窗口要 win32comext.shell，
#    排掉会启动即崩（实测 ModuleNotFoundError: No module named 'win32com'）。
# 4. tkinter 已彻底不用（界面换成 Qt），排掉。
from pathlib import Path
import importlib.util
import os
import re
import shutil
import sys

ROOT = Path(__file__).resolve().parent
# 构建产物默认落在项目内（正常机器）；可用环境变量覆盖，便于在受限环境（比如
# 某些沙箱里 Python 无权在项目目录建子目录）把中间产物挪到可写位置。
#   MIRROR_BUILD_DIR   中间产物（work / spec）
#   MIRROR_DIST_DIR    最终 exe
BUILD = Path(os.environ.get("MIRROR_BUILD_DIR") or (ROOT / "build_pyinstaller"))
DIST = Path(os.environ.get("MIRROR_DIST_DIR") or (ROOT / "dist"))
EXE_NAME = "Mirror_export"

# 界面运行时依赖：缺任何一个都不该继续打包
UI_REQUIRED = ("PyQt6", "qfluentwidgets", "qframelesswindow")

# 明确排除的重依赖（体积大头，本程序一行都不用）
EXCLUDE_MODULES = (
    # qfluentwidgets 毛玻璃间接引入的科学计算栈（默认走 Mica，不用毛玻璃）
    "numpy", "scipy", "pandas", "matplotlib", "PIL", "cv2",
    # 已废弃的 Tk 界面
    "tkinter",
    # Qt 的 QML/Quick 全家桶：本项目只用 Widgets
    "PyQt6.QtQuick", "PyQt6.QtQml", "PyQt6.QtQuickWidgets",
    "PyQt6.QtMultimedia", "PyQt6.QtWebEngineCore", "PyQt6.QtWebEngineWidgets",
    "PyQt6.QtPdf", "PyQt6.QtPdfWidgets", "PyQt6.QtDesigner",
)


def check_ui_dependencies() -> bool:
    """界面依赖自检：缺包时给出可操作提示，而不是打出启动即崩的 exe。"""
    missing = [m for m in UI_REQUIRED if importlib.util.find_spec(m) is None]
    if not missing:
        return True
    print("错误: 缺少界面依赖：" + ", ".join(missing), file=sys.stderr)
    print("  处理: pip install PyQt6 PyQt6-Fluent-Widgets", file=sys.stderr)
    print("  （打包必须在装有这些包的解释器里跑；源码运行同样需要它们）", file=sys.stderr)
    return False


def _version() -> str:
    """读版本号；**唯一来源是 `export.VERSION`**。

    这里不写第二份常量：发版时改一处忘一处，exe 属性与 User-Agent 就会对不上。
    用 import 而不是解析源码文本，顺带保证「打包脚本与导出核心用的是同一个数」。
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import export  # noqa: E402 - 必须在补 sys.path 之后
    return str(export.VERSION)


def _write_version_file(build_dir: Path, version: str) -> Path:
    """生成 PyInstaller 的 Windows 版本资源脚本，返回文件路径。

    为什么生成而不是手工维护一个 .txt：版本号只有 `export.VERSION` 一个来源，
    手工维护第二份必然分叉（否则发版时改一处忘一处）。

    写进 BUILD 目录（已被 .gitignore 忽略），不落仓库。
    """
    parts = [int(x) for x in re.findall(r"\d+", version)[:4]]
    # PyInstaller 的 filevers / prodvers 必须是**四元组**：只给三元组会在
    # 打包时报结构错误，所以补到 4 位（1.3.0 → (1, 3, 0, 0)）。
    while len(parts) < 4:
        parts.append(0)
    v = tuple(parts)

    build_dir.mkdir(parents=True, exist_ok=True)
    path = build_dir / "version_info.txt"
    path.write_text(
        "VSVersionInfo(\n"
        "  ffi=FixedFileInfo(\n"
        f"    filevers={v}, prodvers={v},\n"
        "    mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)\n"
        "  ),\n"
        "  kids=[\n"
        "    StringFileInfo([StringTable('080404B0', [\n"
        f"      StringStruct('FileVersion', '{version}'),\n"
        f"      StringStruct('ProductVersion', '{version}'),\n"
        "      StringStruct('ProductName', 'Mirror_export'),\n"
        "      StringStruct('FileDescription', 'GitHub 只读镜像导出工具'),\n"
        "      StringStruct('InternalName', 'Mirror_export'),\n"
        "      StringStruct('OriginalFilename', 'Mirror_export.exe'),\n"
        "    ])]),\n"
        "    VarFileInfo([VarStruct('Translation', [2052, 1200])])\n"
        "  ]\n"
        ")\n",
        encoding="utf-8",
    )
    return path


def remove_locked_artifact(path: Path) -> bool:
    """删除旧的 exe；被占用时先改名再删。

    为什么不能直接 unlink：Windows 上旧 exe 若还有进程句柄残留（哪怕 Get-Process 已经
    看不到进程），`os.unlink` 会抛 PermissionError，但 **rename 通常能成功**。
    先改名再删能把「明明没在运行却删不掉」这种情况也覆盖掉。
    """
    if not path.exists():
        return True
    try:
        path.unlink()
        return True
    except PermissionError:
        pass
    except OSError:
        pass

    backup = path.with_name(path.name + ".old")
    try:
        if backup.exists():
            backup.unlink()
        path.rename(backup)
    except OSError as e:
        print(f"错误: 无法删除 {path}", file=sys.stderr)
        print(f"  原因: 该 exe 正被占用（{e}）。Windows 会锁住正在执行的程序文件。", file=sys.stderr)
        print("  处理: 请先关闭正在运行的 Mirror_export 窗口，再重新打包。", file=sys.stderr)
        return False
    try:
        backup.unlink()
    except OSError:
        # 删不掉改名后的残留也无所谓，不挡打包
        print(f"提示: 残留 {backup.name} 未能删除，可稍后手动清理", file=sys.stderr)
    return True


def main() -> int:
    if not check_ui_dependencies():
        return 1

    from PyInstaller.__main__ import run

    # clean previous build artifacts but keep existing token cache in dist
    for p in (BUILD, DIST / EXE_NAME):
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
    for name in (f"{EXE_NAME}.exe", "github-mirror-export.exe"):
        if not remove_locked_artifact(DIST / name):
            return 1

    # parents=True：MIRROR_DIST_DIR 可以是多级不存在的路径（如 D:\out\a\b），
    # 只给 exist_ok 时这里会直接 FileNotFoundError。
    DIST.mkdir(parents=True, exist_ok=True)

    version = _version()
    version_file = _write_version_file(BUILD, version)

    args = [
        str(ROOT / "app_gui.py"),
        "--name", EXE_NAME,
        "--onefile",
        "--windowed",
        "--noconfirm",
        "--clean",
        "--distpath", str(DIST),
        "--workpath", str(BUILD / "work"),
        "--specpath", str(BUILD),
        # 版本资源：让 exe 属性里能看到版本（此前 GetFileVersionInfo 报错 1813）
        "--version-file", str(version_file),
        # icons for window / taskbar
        "--icon", str(ROOT / "assets" / "icon.ico"),
        # runtime data next to _MEIPASS: viewer/* and assets icons
        "--add-data", f"{ROOT / 'viewer'}{';' if sys.platform == 'win32' else ':'}viewer",
        "--add-data", f"{ROOT / 'assets' / 'icon.ico'}{';' if sys.platform == 'win32' else ':'}assets",
        "--add-data", f"{ROOT / 'assets' / 'icon-256.png'}{';' if sys.platform == 'win32' else ':'}assets",
        # 本项目的模块：export / gui_core / ui.* 都是运行时动态导入，显式声明更稳。
        #
        # `fullcheck` 与 7 个 `ui.*` 目前靠**静态 import** 被 PyInstaller 发现
        # （ui/window.py 与 export.py 里那两处 `import fullcheck`），而它们都被
        # `try/except` 包成「可缺省」——一旦将来改成 importlib.import_module，
        # 就会**静默漏包**：不报错，只在用户点「检查全量」时丢功能。显式声明
        # 的成本是几行字符串，收益是消灭这一类静默回归。
        "--hidden-import", "export",
        "--hidden-import", "gui_core",
        "--hidden-import", "fullcheck",
        "--hidden-import", "ui",
        "--hidden-import", "ui.window",
        "--hidden-import", "ui.panels",
        "--hidden-import", "ui.widgets",
        "--hidden-import", "ui.theme",
        "--hidden-import", "ui.theme_manager",
        "--hidden-import", "ui.icons",
        # `win32crypt` 是 DPAPI 加密 Token 用的（gui_core）。pywin32 里只有被
        # import 到的子模块才会进包：qframelesswindow 拉进来的是 win32com.shell，
        # win32crypt 没人 import 就**不在包里**（实测旧 exe 的 PYZ 里没有它），
        # 于是加密功能会在打包后直接崩。这里必须显式声明。
        "--hidden-import", "win32crypt",
    ]
    for mod in EXCLUDE_MODULES:
        args += ["--exclude-module", mod]

    print("Running PyInstaller:")
    print(" ", "\n  ".join(args))
    run(args)

    # drop leftover onedir folder if present
    leftover_dir = DIST / EXE_NAME
    if leftover_dir.is_dir():
        shutil.rmtree(leftover_dir, ignore_errors=True)

    exe = DIST / f"{EXE_NAME}.exe"
    if not exe.exists():
        found = list(DIST.rglob(f"{EXE_NAME}.exe"))
        if not found:
            print("ERROR: exe not found", file=sys.stderr)
            return 1
        exe = found[0]

    # ---- 成功分支：清理不该随产物分发的东西 ----
    # 位置很关键：必须放在「exe 确认存在」之后。放到 run(args) 后面会在
    # PyInstaller 失败时也执行，把用户本机的组合缓存白删了。
    removed = _purge_token_cache(DIST)
    if removed:
        print(f"已移除产物目录里的 Token 缓存：{', '.join(removed)}")

    # 清理后必须复核：凭据文件不得随产物外发（含内网仓库名与 out 路径明文）。
    # 这是发版卫生的**硬要求**，与「单个文件删不掉」的宽容处理分两件事。
    leaked = _find_secrets(DIST)
    if leaked:
        print("ERROR: 产物目录仍残留本机凭据文件，已中止：", file=sys.stderr)
        for name in leaked:
            print(f"  {DIST / name}", file=sys.stderr)
        print("  处理: 关闭占用该文件的程序后重跑打包；产物**不得**外发。",
              file=sys.stderr)
        return 1

    print(f"OK: {exe}")
    print(f"Size: {exe.stat().st_size / 1024 / 1024:.2f} MB")
    print(f"Version: {version}")
    return 0


TOKEN_CACHE_NAMES = ("gh_token_cache.json", "gh_token_cache.json.bad")


def _purge_token_cache(dist: Path) -> list:
    """清掉产物目录里的本机凭据，返回被移除的文件名列表。

    README 让用户把 `dist/Mirror_export.exe` 拷到外网机器；若整个目录被压缩
    分发，同目录的 `gh_token_cache.json`（明文或密文）会一起流出去。

    这**曾经**只告警不失败，现已改为「清理后由 `_find_secrets()` 复核并失败」：
    Token 本身是 DPAPI 密文，但文件里的内网仓库名与 out 路径是明文的，
    那部分换机器也能读。清理动作本身仍逐文件尽力（删不掉就跳过、不留异常），
    是否放行由调用方按复核结果决定。
    """
    removed = []
    for name in TOKEN_CACHE_NAMES:
        p = dist / name
        if not p.is_file():
            continue
        # 走 remove_locked_artifact：Windows 上文件被占用时直接 unlink 会
        # PermissionError，而 rename 通常能成功（见同文件该函数注释）。
        if remove_locked_artifact(p):
            removed.append(name)
    return removed


def _find_secrets(dist: Path) -> list:
    """列出产物目录里仍存在的本机凭据文件（清理后复核用）。"""
    return [name for name in TOKEN_CACHE_NAMES if (dist / name).exists()]



if __name__ == "__main__":
    raise SystemExit(main())
