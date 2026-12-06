#!/usr/bin/env python3
"""Mirror_export · 与界面无关的公共逻辑。

这一层**不 import 任何 GUI 库**：组合缓存（读写 / 原子写 / v1 迁移 / 类型防御）、
日志队列、`__PROGRESS__` 机器行解析都集中在这里，供外网导出工具的界面复用。

为什么单独成文件：这些语义是历史上踩过坑的地方（写盘失败不能报「已保存」、
缓存损坏要留 .bad、进度分子必须是「已处理条数」等）。换界面实现时若把它们
留在窗口类里，很容易在重写中丢掉其中一条；集中一处后，逻辑单点、可脱离界面单测。
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

CACHE_VERSION = 2
MAX_PROFILES = 20

# 一个「组合」= 仓库 + 输出目录 + Token + 数量上限 + 各选项开关
PROFILE_FIELDS = (
    "repo",
    "out",
    "token",
    "max_prs",
    "max_issues",
    "max_commits",
    "max_tags",
    "skip_details",
    "include_contents",
    "force",
    "incremental",
    "hub",
)

DEFAULT_PROFILE: Dict[str, Any] = {
    "repo": "",
    "out": "",
    "token": "",
    "max_prs": 80,
    "max_issues": 80,
    "max_commits": 100,
    "max_tags": 50,
    "skip_details": False,
    "include_contents": True,
    "force": True,
    "incremental": True,
    "hub": False,
}


def app_root() -> Path:
    """程序资源根目录：打包后是 _MEIPASS，源码运行是项目目录。"""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent


def exe_dir() -> Path:
    """程序所在目录：打包后是 exe 同目录，源码运行是项目目录。

    用于「跟着程序走的产物」：默认输出目录、日志另存为的起始位置。
    **组合缓存不在这里**，见 `data_dir()`。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _dir_writable(d: Path) -> bool:
    """真的写一个探针文件来判断目录可写。

    为什么不用 `os.access`：Windows 上它对目录的判断不可靠——只读属性、
    继承 ACL、UAC 虚拟化重定向都可能让它说谎，而这些正是我们最需要判准的场景
    （Program Files、只读 U 盘）。
    """
    probe = d / ".mirror_write_probe"
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe.write_bytes(b"x")
        probe.unlink()
        return True
    except OSError:
        try:
            probe.unlink()
        except OSError:
            pass
        return False


def _appdata_dir() -> Path:
    """配置目录的回落位置。

    Windows 用 `%LOCALAPPDATA%\\Mirror_export`（不是 Roaming：这份配置只对本机
    有意义，别的机器解不开加密后的 Token，漫游过去反而制造困惑）；
    其它平台退回 `~/.mirror_export`（源码可能被 Linux 跑）。
    """
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or ""
        if base:
            return Path(base) / "Mirror_export"
    return Path.home() / ".mirror_export"


def data_dir() -> Path:
    """配置目录：**exe 同目录优先，不可写时回落用户配置目录**。

    两级回落的理由：
    * 便携式部署是这个工具的核心场景之一（拷 U 盘、拷到另一台机器），缓存跟着
      exe 走才符合直觉；
    * 但 exe 放在 Program Files、只读 U 盘时同目录不可写，固定写在那里等于
      「每次重启配置全丢」（`save_cache` 会如实返回 False，可用户没有别的选择）。

    注意与 `exe_dir()` 的分界：**产物跟着 exe 走是对的，配置不该**。
    """
    here = exe_dir()
    if _dir_writable(here):
        return here
    return _appdata_dir()


# 本机组合缓存文件（仓库 + 输出目录 + Token + 数量上限 + 选项）
TOKEN_CACHE_FILE = data_dir() / "gh_token_cache.json"


def mask_token(token: str) -> str:
    """Token 的掩码显示形式（真值始终另存，掩码只用于界面）。"""
    token = token or ""
    if len(token) <= 12:
        return token[:4] + "••••" if token else ""
    return f"{token[:6]}…{token[-4:]}"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_profile(raw: dict, fallback_name: str = "") -> dict:
    """把任意来源的字典补齐成完整组合，缺失字段取默认值。

    对**所有**字段都做类型防御：缓存文件可能被手工编辑，任何一个字段类型不对
    都不应让整份缓存读不出来（load_cache 的 except 会把整个文件隔离成 .bad）。
    """
    p = dict(DEFAULT_PROFILE)
    # name 同样要 str() 兜底：直接 .strip() 在 name 是数字/对象时抛 AttributeError，
    # 会让 load_cache 把整份缓存隔离掉，用户看到「0 个组合」且不知原因。
    name = raw.get("name")
    if name is None or name == "":
        name = fallback_name
    p["name"] = str(name or "").strip()
    for k in PROFILE_FIELDS:
        if k not in raw:
            continue
        v = raw[k]
        if k in ("max_prs", "max_issues", "max_commits", "max_tags"):
            try:
                p[k] = int(v)
            except Exception:
                pass
        elif k in ("skip_details", "include_contents", "force", "incremental", "hub"):
            p[k] = bool(v)
        else:
            p[k] = ("" if v is None else str(v)).strip()
    try:
        p["last_used"] = str(raw.get("last_used") or "")
    except Exception:
        p["last_used"] = ""
    return p


def migrate_v1(data: dict) -> dict:
    """v1（tokens 列表 + 全局 last_repo/last_out）→ v2 profiles。

    旧文件不删除，只做就地升级；每条 Token 合成一个组合，
    首个 Token 继承全局的 last_repo / last_out。
    """
    profiles: List[dict] = []
    seen_name = set()
    last_repo = (data.get("last_repo") or "").strip()
    last_out = (data.get("last_out") or "").strip()
    incremental = bool(data.get("incremental", True))
    for item in data.get("tokens") or []:
        if not isinstance(item, dict):
            continue
        tok = (item.get("token") or "").strip()
        if not tok:
            continue
        # 注意：用已生成条数判断「首条」，不能用原始下标
        #（前几项可能因非 dict / 空 token 被 continue 跳过）
        first = not profiles
        # 优先用该 Token 自己记录过的 repo；v1 的 last_repo 只是「最近用过」，
        # 仅在该条目没有 repo 时兜底，不能覆盖已有值（否则会丢用户的仓库信息）
        repo = (item.get("repo") or "").strip() or (last_repo if first else "")
        # 同理，last_out 是全局「最近输出目录」，只补给没有输出目录的首条
        out = (item.get("out") or "").strip() or (last_out if first else "")
        name = repo or f"组合 {len(profiles) + 1}"
        base, n = name, 2
        while name in seen_name:
            name = f"{base} ({n})"
            n += 1
        seen_name.add(name)
        raw = {
            "name": name,
            "repo": repo,
            "out": out,
            "token": tok,
            "incremental": incremental,
            "last_used": item.get("last_used") or "",
        }
        # v1 若已存在这些字段（如手工加过），一并继承，不要退回默认值
        for k in (
            "max_prs",
            "max_issues",
            "max_commits",
            "max_tags",
            "skip_details",
            "include_contents",
            "force",
            "hub",
        ):
            if k in data:
                raw[k] = data[k]
            elif k in item:
                raw[k] = item[k]
        profiles.append(normalize_profile(raw))
    return {
        "version": CACHE_VERSION,
        "profiles": profiles,
        "active": profiles[0]["name"] if profiles else "",
    }


def load_cache() -> dict:
    """读取本机组合缓存；自动把旧版格式迁移为 v2（写回一次）。

    内容解析不出来时把原文件改名为 .json.bad 备份，不静默丢弃也不覆盖。
    """
    empty = {"version": CACHE_VERSION, "profiles": [], "active": ""}
    try:
        if TOKEN_CACHE_FILE.exists():
            data = json.loads(TOKEN_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if isinstance(data.get("profiles"), list):
                    profiles = [
                        normalize_profile(p)
                        for p in data["profiles"]
                        if isinstance(p, dict)
                    ]
                    profiles = [p for p in profiles if p.get("name")]
                    return {
                        "version": CACHE_VERSION,
                        "profiles": profiles,
                        "active": str(data.get("active") or ""),
                    }
                if isinstance(data.get("tokens"), list):
                    # 旧版：迁移后立刻落盘，保证只迁一次
                    migrated = migrate_v1(data)
                    save_cache(migrated)
                    return migrated
    except Exception:
        # JSON 损坏 / 读失败：留一份 .json.bad 再重新开始，避免把内容写没了
        quarantine_cache()
    return empty


def save_cache(data: dict) -> bool:
    """原子写出：先写临时文件再替换，避免写一半断电留下坏 JSON。

    返回是否**真的写成功**。调用方必须据此决定是否提示「已保存」——
    旧实现内部 `except Exception: pass` 吞掉所有写入错误（exe 放在 Program Files、
    只读 U 盘、磁盘满、被杀软锁文件等），GUI 却照样打印「组合已保存」，
    用户以为参数已持久化，重启后全部丢失且全程没有任何错误提示。
    """
    tmp = TOKEN_CACHE_FILE.with_name(TOKEN_CACHE_FILE.name + ".tmp")
    try:
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, TOKEN_CACHE_FILE)
        return True
    except Exception:
        # 清理可能残留的临时文件，避免下次误读
        try:
            tmp.unlink()
        except Exception:
            pass
        return False


def quarantine_cache() -> str:
    """缓存读不出来时备份原文件，避免后续写回把可恢复的内容直接覆盖掉。"""
    try:
        if not TOKEN_CACHE_FILE.exists():
            return ""
        backup = TOKEN_CACHE_FILE.with_name(TOKEN_CACHE_FILE.name + ".bad")
        os.replace(TOKEN_CACHE_FILE, backup)
        return backup.name
    except Exception:
        return ""


def list_profiles() -> List[dict]:
    return load_cache().get("profiles", [])


def get_profile(name: str) -> Optional[dict]:
    name = (name or "").strip()
    for p in list_profiles():
        if p.get("name") == name:
            return p
    return None


def active_profile() -> Optional[dict]:
    """上次使用的组合；active 失效时回落到最近使用的一条。"""
    data = load_cache()
    profiles = data.get("profiles", [])
    if not profiles:
        return None
    act = data.get("active") or ""
    for p in profiles:
        if p.get("name") == act:
            return p
    ordered = sorted(profiles, key=lambda p: p.get("last_used") or "", reverse=True)
    return ordered[0]


def upsert_profile(profile: dict, make_active: bool = True) -> dict:
    """按 name 覆盖或新增一条组合，返回规范化后的结果。"""
    p = normalize_profile(profile, fallback_name=profile.get("name", ""))
    if not p["name"]:
        raise ValueError("组合名称不能为空")
    p["last_used"] = p.get("last_used") or now_iso()
    data = load_cache()
    profiles = data.get("profiles", [])
    replaced = False
    for i, old in enumerate(profiles):
        if old.get("name") == p["name"]:
            profiles[i] = p
            replaced = True
            break
    if not replaced:
        if len(profiles) >= MAX_PROFILES:
            raise ValueError(f"组合最多 {MAX_PROFILES} 个，请先删除不用的")
        profiles.append(p)
    data["profiles"] = profiles
    data["version"] = CACHE_VERSION
    if make_active:
        data["active"] = p["name"]
    if not save_cache(data):
        # 写盘失败必须让调用方知道，否则界面会打印「已保存」的假成功日志
        raise OSError(f"组合缓存写入失败：{TOKEN_CACHE_FILE}")
    return p


def delete_profile(name: str) -> None:
    name = (name or "").strip()
    data = load_cache()
    data["profiles"] = [p for p in data.get("profiles", []) if p.get("name") != name]
    if data.get("active") == name:
        # 清空 active，交由 active_profile() 按 last_used 回落到最近使用的组合
        data["active"] = ""
    save_cache(data)


def rename_profile(old_name: str, new_name: str) -> None:
    new_name = (new_name or "").strip()
    if not new_name:
        raise ValueError("组合名称不能为空")
    data = load_cache()
    profiles = data.get("profiles", [])
    if any(p.get("name") == new_name for p in profiles if p.get("name") != old_name):
        raise ValueError(f"组合「{new_name}」已存在")
    hit = False
    for p in profiles:
        if p.get("name") == old_name:
            p["name"] = new_name
            hit = True
    if not hit:
        raise ValueError("该组合不存在")
    if data.get("active") == old_name:
        data["active"] = new_name
    save_cache(data)


class LogWriter:
    """把 print 重定向到队列，供界面消费（导出线程里替换 sys.stdout/stderr）。"""

    def __init__(self, q):
        self.q = q

    def write(self, s: str):
        s = (s or "").rstrip("\n")
        if s:
            self.q.put(s)

    def flush(self):
        pass


# ---------- 日志分级（界面着色用，纯逻辑便于单测） ----------

# 级别常量：界面按级别取颜色，测试直接比对字符串
LOG_ERROR = "error"
LOG_WARN = "warn"
LOG_CACHE = "cache"
LOG_SUCCESS = "success"
LOG_INFO = "info"

_ERROR_PREFIXES = (
    "[错误]",
    "[失败]",
    "错误：",
    "错误:",
    "导出失败",
    "Traceback (most recent call last)",
)
_WARN_PREFIXES = ("[warn]", "[警告]", "[rate-limit]")
# 成功提示只看**行首**：组合名是用户可控的，锚定后「已保存组合「失败试验」」不会因为名字里有
# 「失败」就被判成 error，反过来进度行里的 commit 文案也不会因为含「已保存」被判成 success。
_SUCCESS_PREFIXES = ("已保存组合", "已新建组合", "已删除组合", "已重命名组合", "完成。")
# 进度行结构：`{stage} [{done}/{total} {pct:3d}%]` 后跟行尾或 ` · {note}`
# note 里可能塞了**上游可控文本**（commit 首行 / PR 标题 / tag / 文件路径），所以这类行
# 必须在任何关键词规则之前被认出来，按 info 着色 —— 绝不让判定规则去读 note 的内容。
# 尾部 `(?:\s|$)` 卡住形状：`progress()` 只会在 `]` 之后接 ` · note` 或直接结束。
_PROGRESS_RE = re.compile(r"^[^\[\]]{1,32}\[\d+/\d+\s+\d+%\](\s|$)")
# traceback 续行里的裸异常行：`ValueError: ...` / `requests.exceptions.HTTPError: ...`
_EXC_LINE_RE = re.compile(r"^(?:[A-Za-z_][\w.]*)?(?:Error|Exception)\b")
# 缓存写盘失败：必须锚定「」保存失败：」这个位置，不能用 `"失败" in text` ——
# 组合名是用户可控的，名叫「失败试验」的组合**保存成功**时也会命中子串（实测误判成 error）。
_CACHE_FAIL_RE = re.compile(r"^\[缓存\]\s*组合「.*」保存失败[：:]")
# 组合重命名的成功行文案是「组合「旧」已重命名为「新」」，与其余 `已XX组合` 语序相反
_RENAME_RE = re.compile(r"^组合「.*」已重命名为「")
# 全量检查的日志行（fullcheck.render_text）：**每一行都以 `[检查]` 开头**，
# 正文里是仓库名、文件路径、缺失 sha 等**上游可控文本**，绝不能让关键词规则去读它。
# 与进度行同理，认出来后直接按 info 着色（问题行仍由 `[warn]` 前缀走 warn）。
_CHECK_RE = re.compile(r"^\[检查\](\s|$)")
# 检查总结行（`fullcheck.brief()` 的两句话）要**按结论着色**：
# 有漏是黄、通过是绿、判不了是蓝。级别由行首的固定标记决定，不看正文 ——
# 正文里是仓库名 / 路径 / 缺失 sha 等上游可控文本（issue #28 的教训）。
#   `[检查·注意]`  → warn    （镜像不完整）
#   `[检查·通过]`  → success （全量通过）
#   `[检查·未知]`  → cache   （拿不到远端数据；用青紫色与"通过"区分开）
_CHECK_NOTICE_RE = re.compile(r"^\[检查·(注意|通过|未知)\](\s|$)")
_CHECK_NOTICE_LEVEL = {
    "注意": LOG_WARN,
    "通过": LOG_SUCCESS,
    "未知": LOG_CACHE,
}


def classify_log_line(line: str) -> str:
    """把一行导出日志归类成 error / warn / cache / success / info。

    导出核心（`export.py`）输出的文案是稳定的中文/英文前缀，这里只做**只读**判定，
    不改任何日志内容 —— 界面着色失败最多是颜色不对，不会影响导出行为。

    **判定只看行首语义标记，禁止「整行含关键词」判定**：曾用 `"失败" in text` 兜底，
    结果统计行（`正文图片: 新下 0, 复用 5, 失败/跳过 0`）、带「失败」二字的 commit message /
    PR 标题 / issue 标题全被误标红（issue #28）。真失败在日志里都有固定标记，
    按标记判定即可，不需要也不允许按字面猜。

    同一条纪律适用于**所有**级别：`"已保存" in text` 这类成功判定同样会误伤 ——
    进度行的 note 里就有 commit 首行，`fix:导出进行时将可选控件冻结 导出完成后恢复`
    会被判成成功绿。凡是"正文里出现某词"的规则都不可靠，因为正文里是上游可控文本。

    判定顺序很重要：
    1. **进度行最先判**：行首是 `{阶段} [n/m p%]` 形态的行一律 info，因为其 note 里塞着
       上游可控文本（commit 首行 / PR 标题 / tag / 文件路径），让任何关键词规则去读它
       都会把「上游文案」变成「日志级别」（issue #28 的第二种表现：带「导出完成后恢复」
       的 commit 被标成成功绿）；
    2. **`[检查]` 行紧随其后**：全量检查的每一行都以它开头，正文同样是仓库名 / 路径 /
       缺失 sha 这类上游可控文本；
    3. 行首 error 前缀其次 —— `[缓存] ... 保存失败：xxx` 要让写盘失败一眼可见；
    4. `[warn]` 必须排在缓存/成功判定之前，`[warn] xx 失败` 不能被误升级成 error；
    5. 成功判定**只看行首**（`_SUCCESS_PREFIXES`），不做子串匹配。
    """
    text = (line or "").strip()
    if not text:
        return LOG_INFO

    # 进度行最先判：note 里是上游可控文本，任何关键词规则都不许读它（见块注释）
    if _PROGRESS_RE.match(text):
        return LOG_INFO

    # 检查总结行要**先于** `[检查]` 判：它是 `[检查·注意]` 这种带语义的变体，
    # 若先被 `_CHECK_RE` 认成普通进度行，黄/绿/蓝就没了。
    m = _CHECK_NOTICE_RE.match(text)
    if m:
        return _CHECK_NOTICE_LEVEL[m.group(1)]

    # 全量检查的日志行同理：行首固定 `[检查]`，正文里是仓库名 / 文件路径 /
    # 缺失 sha 等上游可控文本，一旦落到下面的关键词规则里就会被误染。
    # 放在这里而不是放到末尾，是为了让它**先于**任何未来的新规则生效。
    if _CHECK_RE.match(text):
        return LOG_INFO

    if text.startswith(_ERROR_PREFIXES):
        return LOG_ERROR
    # traceback 的续行：`  File "...", line N` / 裸的 `XxxError: ...`
    if text.startswith('File "'):
        return LOG_ERROR
    if _EXC_LINE_RE.match(text):
        return LOG_ERROR
    # 缓存写盘失败同样属于错误（提示语承诺「已保存」却失败，用户必须看见）
    if _CACHE_FAIL_RE.match(text):
        return LOG_ERROR

    if text.startswith(_WARN_PREFIXES):
        return LOG_WARN

    if text.startswith("[缓存]"):
        return LOG_CACHE

    if text.startswith(_SUCCESS_PREFIXES) or _RENAME_RE.match(text):
        return LOG_SUCCESS

    return LOG_INFO


def summarize_failure(lines: list, fallback: str = "导出失败，详见日志") -> str:
    """从错误相关的日志行里挑一句最适合放在界面上当「失败原因」的摘要。

    优先用 `[错误]` 行（那是导出线程自己给的可读说明），其次任意 error 级行；
    都没有就退回最后一条非空日志。结果截断到 160 字符，避免把整段 traceback 塞进状态栏。

    `fallback` 是「一行可用日志都没有」时的兜底句。默认值保持导出侧口径不变（既有
    调用与用例不受影响）；检查侧要传自己的句子——它弹的提示条标题是「检查失败」，
    正文若还说「导出失败」，同一张卡片里就自相矛盾了。
    """
    picked = ""
    for line in lines:
        text = (line or "").strip()
        if not text:
            continue
        if text.startswith("[错误]"):
            picked = text
            break
        if not picked and classify_log_line(text) == LOG_ERROR:
            picked = text
    if not picked:
        for line in reversed(lines):
            text = (line or "").strip()
            if text:
                picked = text
                break
    if not picked:
        return fallback
    return picked if len(picked) <= 160 else picked[:157] + "..."


# ---------- 进度协议（__PROGRESS__{json}） ----------

def parse_progress(payload: str) -> Optional[dict]:
    """把 `__PROGRESS__` 后面的 JSON 解析成界面要用的四段信息。

    口径与导出侧约定一致（ARCHITECTURE「进度协议」）：
    - `overall` 由 exporter 算好；缺字段的旧 exporter 退回 `done/total`；
    - 「总任务进度」= 已完成阶段数 / 本轮总阶段数，正在执行的阶段算未完成，
      故阶段开始时显示 `idx-1/N`、该阶段跑满后显示 `idx/N`；
    - 说明文本截断到 60 字符。
    """
    try:
        info = json.loads(payload)
    except Exception:
        return None
    if not isinstance(info, dict):
        return None

    stage = str(info.get("stage") or "")
    done = int(info.get("done") or 0)
    total = int(info.get("total") or 0)
    note = str(info.get("note") or "")
    overall = info.get("overall")
    stage_idx = int(info.get("stage_idx") or 0)
    stage_n = int(info.get("stage_n") or 0)

    # 全局加权百分比由 exporter 算好；缺失时退回阶段内百分比（兼容旧 exporter）
    if overall is None:
        overall = int(done * 100 / total) if total else 0
    try:
        overall = max(0, min(100, int(overall)))
    except Exception:
        overall = 0

    if stage_idx and stage_n:
        finished = stage_idx if (total and done >= total) else stage_idx - 1
        finished = max(0, min(stage_n, finished))
        stages_text = f"{finished}/{stage_n}"
    else:
        stages_text = "0/0"

    if note:
        note = note if len(note) <= 60 else note[:57] + "..."

    return {
        "stage": stage,
        "done": done,
        "total": total,
        "overall": overall,
        "pct_text": f"{overall}%",
        "stages_text": stages_text,
        "count_text": f"{done}/{total}" if total else "0/0",
        "detail_text": f"{stage} · {note}" if note else stage,
        "status_text": (
            f"{stage} {done}/{total}（{overall}%）" if total else f"{stage}（{overall}%）"
        ),
    }
