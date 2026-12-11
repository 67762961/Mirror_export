#!/usr/bin/env python3
"""Mirror_export · 全量检查（镜像包完整性判定，issue #30）。

判定一个已经导出的镜像包「全不全」，**不重新拉一遍**。分两半：

- 离线半边：只读包内数据，查「包自己有没有破洞」——某条 PR 的 diff 没抓到、
  某条 commit 的父提交不在本地（历史断层）、某张图上写了却不在树里。不联网，
  也不会因为上游更新而变化。
- 联网半边：拿远端当前总数与本地条数比，判断是不是被 `--max-prs` 这类
  上限截断，并列出具体缺了哪几条。

四态模型（**核心纪律**：不许把「不知道」说成「不完整」，**也不许把「知道」
说成「不知道」**）：

- ``complete``   远端总数拿到了，且本地不少；
- ``incomplete`` 有确凿证据：撞上限 / **开关已知为关时**的成功标记缺失 / 差集非空 / 树被截断；
- ``unknown``    远端取不到，或**旧包没记录当时的参数、而这一项恰好只能靠参数判**；
- ``skipped``    包是带 `--skip-details` 这类选项导出的，该项本来就不抓。

为什么必须四态：现网的历史包都没有 `meta.options` / `limits.tags`，
二态判定会让新版一上线就把所有旧包标成「不完整」，用户从此不信这个按钮。

**旧包判定按证据分级，不按「有没有自述块」一刀切**（P1-4 的修法）：

1. 条目自带成功标记（``files_fetched=true`` / ``has_diff=true`` / …）或带非空内容
   → ``complete``。旧包里的 664 条 ``has_diff=true`` 就是这种**正向证据**，不能因为
   「缺 ``options``」把它一起抹成「无法判断」——那是把「知道」说成「不知道」，
   与第一条纪律同源的反向错误。
2. 缺失只以「标记为 false / 键不存在」的形式出现，而判断该缺究竟出自「用户跳过」
   还是「抓取失败」所需的开关又未知 → ``unknown``。
3. 只有开关**已知且为关**时，缺失才是确凿的 ``incomplete``。

粒度是**逐条目、逐字段**（``collect_local_facts()`` 的 ``self_description``），
不是「整块 meta 有没有 options」：现网 11 月的包都有 ``limits``、都没有
``options``，只看整块会把 limits 里已知的那部分也一并作废。

本模块**只做判定与报告**，不做补拉：缺失项的修复交给下一次导出（增量导出会
累积缓存）。AGENTS.md 明确禁止在第二处再写一份下载口径。
"""

from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path

import export as ex

# --- 判定结果的四态 + 一个「主动跳过」 ---
ST_COMPLETE = "complete"
ST_INCOMPLETE = "incomplete"
ST_UNKNOWN = "unknown"
ST_SKIPPED = "skipped"

# `unknown` 的**成因**：界面与报告要据此给出「下一步做什么」，而两种动作完全不同
# （远端取不到 → 联网再查；旧包没记录参数 → 用新版本重导）。让界面从中文 reason
# 里正则抠字既不可靠也不好测，所以做成结构化字段，与 `fix_param` 同一思路。
UC_REMOTE = "remote"      # 远端取不到（网络 / 权限 / GraphQL 与 REST 都失败）
UC_LEGACY = "legacy"      # 旧包没记录当时的参数，或旧版从不抓这类内容
UC_PACKAGE = "package"    # 包内缺判定基准（例如没有可定位的主干 tip）

# 报告里的固定条目（顺序即展示顺序）
ITEM_ORDER = [
    "commits", "prs", "issues", "tags", "releases", "branches",
    "pr_details", "pr_comments", "issue_comments", "commit_diffs",
    "files", "images", "body_images",
]

ITEM_LABELS = {
    "commits": ("Commit", "条"),
    "prs": ("PR", "个"),
    "issues": ("Issue", "个"),
    "tags": ("Tag", "个"),
    "releases": ("Release", "个"),
    "branches": ("分支", "个"),
    "pr_details": ("PR 详情", "个"),
    "pr_comments": ("PR 评论", "个"),
    "issue_comments": ("Issue 评论", "个"),
    "commit_diffs": ("Commit diff", "条"),
    "files": ("文件", "项"),
    "images": ("仓库图片", "张"),
    "body_images": ("正文图片", "张"),
}

# 报告里 missing 列表的保留上限：再多就该直接「重导一轮」而不是列清单了
MISSING_KEEP = 50


def _item(key: str, *, local=None, remote=None, status=ST_UNKNOWN,
          reason: str = "", missing=None, hint: str = "",
          fix_param: str = "", fix_value=None, unknown_cause: str = "") -> dict:
    """构造一个报告条目。字段固定，GUI 与 md 渲染都按这份结构读。

    `fix_param` / `fix_value` 是**结构化的补拉建议**（例如 `max_prs=29`），
    给「两句话总结」直接拼用；`hint` 仍是给人看的自然语言句子。
    两者分开是因为总结要的是「把什么设置到多少」，而从一句中文里抠参数
    既不可靠也不可测。

    `unknown_cause` 只在 `status == ST_UNKNOWN` 时有意义，取值见 `UC_*`：
    `brief()` 据它决定第二句说「联网再查」还是「重导一次」。
    空串**不落键**，这样旧报告的字段集合保持不变（schema 只追加、不改形状）。
    """
    label, unit = ITEM_LABELS[key]
    missing = list(missing or [])
    entry = {
        "key": key,
        "label": label,
        "unit": unit,
        "local": local,
        "remote": remote,
        "status": status,
        "reason": reason,
        "missing": missing[:MISSING_KEEP],
        "missing_count": len(missing),
    }
    if hint:
        entry["hint"] = hint
    if fix_param:
        entry["fix_param"] = fix_param
        entry["fix_value"] = fix_value
    if unknown_cause:
        entry["unknown_cause"] = unknown_cause
    return entry


# ---------------------------------------------------------------- 读包

def load_package(out: Path) -> dict:
    """读包内 data/*.js 与 assets/.index.json，返回原始数据集。

    复用 `export.load_previous_export()`：解析口径（`window.GH_DATA.<name>=`
    与 `<\\/` 反转义）只允许有一份实现，检查侧再写一遍必然分叉。
    """
    return ex.load_previous_export(Path(out))


def local_main_tip(data: dict) -> str | None:
    """本地主干的 tip sha。

    优先取 `graph.refs.branches[默认分支]`（导出时就是这么写的）；
    旧包没有 graph.refs 时退回「commits 里最新的那条」——它通常就是本轮窗口的
    HEAD，虽然不如 refs 精确，但比没有好。都取不到返回 None。
    """
    meta = data.get("meta") or {}
    graph = data.get("graph") or {}
    branch = meta.get("default_branch") or "main"
    refs = (graph.get("refs") or {}).get("branches") or {}
    if refs.get(branch):
        return refs[branch]
    commits = [c for c in (data.get("commits") or []) if isinstance(c, dict) and c.get("sha")]
    if not commits:
        return None
    def _ts(c):
        return c.get("committer_date") or c.get("author_date") or ""
    return max(commits, key=_ts).get("sha")


def commit_index(data: dict) -> dict:
    """把所有已知 commit 的 sha 收成一张表（含 graph 节点，但标记 stub）。

    只有主干 commits 里的是「真实记录」；graph 节点里可能是 stub（父提交不在
    镜像内的占位），查历史断链时必须区分，否则 stub 会被当成「抓到了」。
    """
    idx: dict = {}
    for c in data.get("commits") or []:
        if isinstance(c, dict) and c.get("sha"):
            idx[c["sha"]] = c
    for n in (data.get("graph") or {}).get("nodes") or []:
        if not isinstance(n, dict) or not n.get("sha"):
            continue
        sha = n["sha"]
        if sha in idx:
            continue
        idx[sha] = n
    return idx


def _is_real_commit(entry) -> bool:
    """该条目是「真的抓到过」，而不是占位 stub。"""
    if not isinstance(entry, dict):
        return False
    if entry.get("stub"):
        return False
    return True


# ---------------------------------------------------------------- 离线判定

def check_history_gaps(data: dict) -> tuple:
    """沿 parents 从主干 tip 往回走，找出「父提交不在本地」的断点。

    这是**纯离线**的回溯完整性判定：镜像只累积从 HEAD 往回的若干条，理论上
    到达根提交即闭环；一旦某个父 sha 在本地没有**真实记录**，说明中间有洞
    （导出窗口跳过、或某轮只拉了部分）。stub 节点只是「知道有这么个提交」的
    占位，同样算没抓到。

    返回 `(可达的真实提交条数, 断链 sha 列表, 是否已到达根提交, 坏包 tip)`。

    第四项是 P1-6 的修正：以前 tip 不存在与 tip 不在索引都返回 `(0, [], False)`，
    两者**不可区分**，调用方只能一律判 `unknown`。但它们的成因完全不同 ——
    「包里没记主干 tip」是旧包缺基准（联网也查不出来），而「记了 tip、包里却没有
    这条提交的记录」是**包自身坏了**（`commits.js` 与 `graph.js` 对不上），
    属于确凿的 `incomplete`。坏包 tip 用空串表示「不是这种情形」。
    """
    idx = commit_index(data)
    tip = local_main_tip(data)
    if not tip:
        return 0, [], False, ""
    if tip not in idx:
        # 有 tip 但本地没有它的记录 —— 包坏了，不是「不知道」
        return 0, [], False, tip
    seen: set = set()
    gaps: list = []
    reached_root = False
    stack = [tip]
    while stack:
        sha = stack.pop()
        if not sha or sha in seen:
            continue
        entry = idx.get(sha)
        if entry is None or not _is_real_commit(entry):
            # 完全没记录、或只有 stub 占位 —— 都是「这里断了」
            seen.add(sha)
            gaps.append(sha)
            continue
        seen.add(sha)
        parents = [p for p in (entry.get("parents") or []) if p]
        if not parents:
            reached_root = True
        stack.extend(parents)
    return len(seen) - len(gaps), gaps, reached_root, ""


def check_files(data: dict) -> dict:
    """文件树与文件内容的离线覆盖情况。

    - `files.tree` 是否被 GitHub 截断（`files.truncated`）；
    - 树里每个 blob 是否都在 `files.tree` 里（写漏）；
    - 应当缓存的文本是否真的在 `files.contents` 里 —— 判据复用导出口径
      （`is_textish` + `max_file_bytes`），不能另写一套。
    """
    files = data.get("files") or {}
    meta = data.get("meta") or {}
    limits = meta.get("limits") or {}
    options = meta.get("options") or {}
    max_bytes = limits.get("file_bytes") or 400_000
    tree = [t for t in (files.get("tree") or []) if isinstance(t, dict)]
    contents = files.get("contents") or {}

    blobs = [t for t in tree if t.get("type") == "blob" and t.get("path")]
    if options.get("include_contents") is False:
        expect_text = []
        text_skipped = True
    else:
        expect_text = [
            t["path"] for t in blobs
            if ex.is_textish(t["path"]) and (t.get("size") or 0) <= max_bytes
        ]
        text_skipped = False
    missing_text = [p for p in expect_text if p not in contents]

    return {
        "tree_total": len(tree),
        "tree_blobs": len(blobs),
        "tree_truncated": bool(files.get("truncated")),
        "expect_text": len(expect_text),
        "contents": len(contents),
        "missing_text": missing_text,
        "text_skipped": text_skipped,
        "paths": {t["path"] for t in blobs},
    }


def check_images(data: dict, out: Path) -> dict:
    """图片的离线覆盖情况：仓库树内图 + 正文外链图。"""
    files = data.get("files") or {}
    meta = data.get("meta") or {}
    options = meta.get("options") or {}
    tree = [t for t in (files.get("tree") or []) if isinstance(t, dict)]
    index = ex.load_asset_index(Path(out))
    assets = Path(out) / "assets"

    def _present(rel: str) -> bool:
        p = assets / rel
        try:
            return p.is_file() and p.stat().st_size > 0
        except OSError:
            return False

    missing_repo = []
    repo_imgs = 0
    for t in tree:
        if t.get("type") != "blob" or not t.get("path"):
            continue
        if Path(t["path"]).suffix.lower() not in ex.IMAGE_EXT:
            continue
        repo_imgs += 1
        rel = ex.asset_rel(t["path"])
        # 索引命中还不够：文件被删/为 0 字节同样算缺
        if index.get(t["path"]) != t.get("sha") or not _present(rel):
            missing_repo.append(t["path"])

    image_map = meta.get("image_map") or {}
    missing_body = []
    for url, rel in image_map.items():
        if not rel or not _present(str(rel)):
            missing_body.append(url)

    return {
        "repo_images": repo_imgs,
        "missing_repo": missing_repo,
        "body_images": len(image_map),
        "missing_body": missing_body,
        # 只认「明确写了 True」：缺 options 时要留给调用方判 unknown，
        # 不能在这里先 `bool()` 成 False，否则旧包永远走不到「判不了」那条分支。
        "assets_skipped": options.get("no_assets") is True,
        "assets_present": _any_asset_file(assets),
    }


def _any_asset_file(assets: Path) -> bool:
    """`assets/` 里是否**看起来**存过东西。

    用途是区分「`--no-assets` 主动跳过」与「该下却没下」：旧包没记录 `no_assets`
    时，这两者在数据上只差一个「assets 里有没有文件」。

    判据是「索引非空 **或** 目录里存在任一非索引文件」，**刻意不做全量核对**：
    - 只看索引不够：索引只收仓库树内的图，正文外链图落在 `externals/`、不进索引；
    - 但只看文件也不够：目录里可能只剩 `.index.json` 而所有图都被删了。

    因此这是**启发式**，不是精确核对：索引非空但图片文件已被删除时，
    本函数仍然返回 True（即把「漏下」误判成「下过」）。这个方向是安全的 ——
    它让该项落进 `incomplete`（宁可说缺）而不是 `unknown`（说判不了）。
    真要精确核对，得逐个比对索引里的 path 与磁盘文件，代价是遍历整个目录树，
    而这里只为一个「有没有下过」的粗判，不值得。

    早退：命中第一个文件就返回，不做全目录统计（大包 assets 可达数千个）。
    """
    if ex.load_asset_index(assets.parent):
        return True
    try:
        for p in assets.rglob("*"):
            if p.is_file() and p.name != ".index.json":
                return True
    except OSError:
        return False
    return False


def _bool_or_none(v):
    """只认真正的 bool；其余一律 None（= 不知道）。

    `bool("false")` 是 True —— 把「明确没跳过」读成「跳过了」，方向完全相反。
    旧包可能被人手改过，宁可记成「不知道」也不能猜。
    """
    return v if isinstance(v, bool) else None


def _self_description(meta: dict) -> dict:
    """哪些「当时的参数」能从 meta 里确定地读出来（逐字段三态）。

    **必须是逐字段、不是「整块 meta 有没有 options」**：现网 11 月的包都有
    `limits`（老版本就在写）、都没有 `options`（#30 才加）。只看整块会把
    limits 里已知的那部分也一并作废，反向抹掉证据。

    取值三态：True / False / None（None = 不知道）。用 None 而不是「缺键」
    表达未知，是不让下游误用 `.get()` 的默认值 —— 那正是 P1-4 的成因。

    只登记判定真正需要的 5 个开关 + 2 个块级标记，不做通用反射：
    多登记一个用不上的，就多一处「改了判据却忘了同步这里」。
    """
    limits = meta.get("limits") if isinstance(meta.get("limits"), dict) else {}
    options = meta.get("options") if isinstance(meta.get("options"), dict) else {}
    fb = limits.get("file_bytes")
    return {
        # 块级：报告里一眼看出「这个包是哪一代导出的」
        "limits": bool(limits),
        "options": bool(options),
        # 决定「缺」是否可能出自主动跳过
        "skip_details": _bool_or_none(options.get("skip_details")),
        "include_contents": _bool_or_none(options.get("include_contents")),
        "no_assets": _bool_or_none(options.get("no_assets")),
        # `--no-branches` 比 meta.options 早得多（6f7a370 就有该开关，
        # f528f3a 才开始写 options）：带它导出的旧包，branches=[] 与
        # 「被 --max-branches 截断」在数据上不可区分，必须一起三态化。
        "no_branches": _bool_or_none(options.get("no_branches")),
        # 决定「应当缓存哪些文本」的分母
        "file_bytes": fb if isinstance(fb, int) else None,
    }


def collect_local_facts(out: Path) -> dict:
    """一次性把离线判定需要的全部事实读出来。

    联网部分（C4/C5）也用这份 facts 的 `data` / `paths`，避免重复解析大文件。
    """
    out = Path(out)
    data = load_package(out)
    meta = data.get("meta") or {}
    return {
        "out": out,
        "data": data,
        "meta": meta,
        "limits": meta.get("limits") or {},
        "options": meta.get("options") or {},
        "self_description": _self_description(meta),
        "repo": meta.get("repo"),
        "default_branch": meta.get("default_branch") or "main",
        "local_tip": local_main_tip(data),
        "counts": {
            "commits": len(data.get("commits") or []),
            "prs": len(data.get("prs") or []),
            "issues": len(data.get("issues") or []),
            "tags": len(data.get("tags") or []),
            "releases": len(data.get("releases") or []),
            "branches": len(data.get("branches") or []),
        },
        "history": check_history_gaps(data),
        "files": check_files(data),
        "images": check_images(data, out),
    }


def offline_items(facts: dict) -> dict:
    """只靠本地事实就能落定的条目（键 → 报告条目）。

    这里**不给 remote 数字**，也不判「整体完整」：联网项由 C4/C5 补齐。

    **旧包按证据分级判，不按「有没有自述块」一刀切**（见模块 docstring 三条纪律）。
    所有判定都先问「这个项依赖的那个开关，我们知道吗」：
    知道才敢下 `incomplete`，不知道只能 `unknown`；而条目自带的正向证据
    （成功标记 / 非空内容）永远优先，哪怕 meta 里什么都没有。
    """
    data = facts["data"]
    # `self_description` 以 facts 里那份为准；缺键时用 facts 的 limits / options 现算补上。
    # 手工构造的 facts（测试、外部调用方）常常只给几键甚至只给 options，直接下标会
    # KeyError —— 而这条兼容路径本来就是为这种调用方准备的，做一半等于没做。
    sd = _self_description({"limits": facts.get("limits") or {},
                            "options": facts.get("options") or {}})
    sd.update(facts.get("self_description") or {})
    known_skip = sd["skip_details"]        # True / False / None
    items = {}

    # -- 详情空洞 --
    # 三种 holes 必须分开看（旧包最容易被误判的地方）：
    #   files_fetched=True / files 非空  → 抓到过（正向证据），根本不算 hole；
    #   files_fetched=False             → 明确「本轮没抓」，可能是 --skip-details 也可能是失败；
    #   两个键都没有                     → 键是后加的，旧包天生没有 → 更是「说不清」。
    # 所以只有「跳过开关已知且为关」时，holes 才是确凿空洞。
    prs = data.get("prs") or []
    if known_skip is True:
        items["pr_details"] = _item("pr_details", local=len(prs), status=ST_SKIPPED,
                                    reason="导出时用了 --skip-details，本轮本就不抓 PR diff")
    else:
        # 旧包的 PR 可能没有 files_fetched 字段（该标记是后加的）：老接口下
        # 「有非空 files」同样算抓到了，与导出侧的复用判据保持同一口径
        holes = [p.get("number") for p in prs if isinstance(p, dict)
                 and not p.get("files_fetched") and not p.get("files")]
        if holes and known_skip is None:
            items["pr_details"] = _item(
                "pr_details", local=len(prs) - len(holes), status=ST_UNKNOWN,
                unknown_cause=UC_LEGACY,
                reason=(f"{len(holes)} 个 PR 的 diff 没有成功标记，而本包没有记录"
                        "当时的 --skip-details 参数，无法判断是跳过还是没抓到"),
                hint="用新版本重导一次会写入该参数并补齐 PR diff",
            )
        else:
            items["pr_details"] = _item(
                "pr_details", local=len(prs) - len(holes), remote=None,
                status=ST_INCOMPLETE if holes else ST_COMPLETE,
                reason=(f"{len(holes)} 个 PR 的 diff 没抓到（files_fetched=false），"
                        "再导出一轮会补" if holes else "全部 PR 的 diff 都抓到了"),
                missing=[str(n) for n in holes],
            )

    # -- PR 对话评论 --
    # **只认新键 pr_comments_fetched，绝不认旧的 comments_fetched**：
    # 旧实现（/pulls 列表没有 comments 字段 → 闸门恒假）给所有 PR 写过
    # 假的 comments_fetched=true，认它等于把「一条都没抓过」判成完整。
    if known_skip is True:
        items["pr_comments"] = _item("pr_comments", local=len(prs), status=ST_SKIPPED,
                                     reason="导出时用了 --skip-details，本轮本就不抓 PR 评论")
    else:
        def _pc_confirmed(p: dict) -> bool:
            return bool(p.get("pr_comments_fetched") or p.get("issue_comments"))

        pholes = []
        unconfirmed = []
        for p in prs:
            if not isinstance(p, dict) or _pc_confirmed(p):
                continue
            if (p.get("comments") or 0) > 0:
                pholes.append(p.get("number"))
            else:
                unconfirmed.append(p.get("number"))

        if pholes and known_skip is None:
            # 与 pr_details 同理：有评论却没内容，可能是 --skip-details 也可能是失败
            items["pr_comments"] = _item(
                "pr_comments", local=len(prs) - len(pholes), status=ST_UNKNOWN,
                unknown_cause=UC_LEGACY,
                reason=(f"{len(pholes)} 个 PR 有评论却没有内容，而本包没有记录"
                        "当时的 --skip-details 参数，无法判断是跳过还是没抓到"),
                hint="用新版本重导一次会写入该参数并补齐 PR 评论",
            )
        elif pholes:
            items["pr_comments"] = _item(
                "pr_comments", local=len(prs) - len(pholes), status=ST_INCOMPLETE,
                reason=f"{len(pholes)} 个 PR 的对话评论没抓到，再导出一轮会补",
                missing=[str(n) for n in pholes],
                hint="再导出一轮即可；增量不会重下已有内容",
            )
        elif unconfirmed:
            # 旧版导出从不抓 PR 评论，旧包既没内容也没标记 ——
            # 说「完整」等于把已知缺陷洗白，说「不完整」又没有洞的确凿证据，
            # 只能 unknown（四态纪律：不许把「不知道」说成「不完整」）。
            items["pr_comments"] = _item(
                "pr_comments", local=len(prs) - len(unconfirmed), status=ST_UNKNOWN,
                unknown_cause=UC_LEGACY,
                reason=(f"{len(unconfirmed)} 个 PR 没有 PR 评论成功标记"
                        "（旧版导出从不抓取 PR 对话评论），无法判断"),
                hint="再导出一轮会补齐 PR 评论并写入 pr_comments_fetched 标记",
            )
        else:
            items["pr_comments"] = _item(
                "pr_comments", local=len(prs), status=ST_COMPLETE,
                reason="全部 PR 的对话评论都已确认",
            )

    issues = data.get("issues") or []
    if known_skip is True:
        items["issue_comments"] = _item("issue_comments", local=len(issues), status=ST_SKIPPED,
                                        reason="导出时用了 --skip-details，本轮本就不抓评论")
    else:
        # 与导出侧的复用判据**同一口径**：有成功标记，或确实存下了非空评论。
        #
        # 关键：`/issues` 列表项的 comments 是**权威值**，0 就确定「本来没有评论」，
        # 此时哪怕没有 comments_fetched 标记也**不是洞** —— 老包（该标记是后加的）
        # 里的无评论条目天生没有标记，把它们判成不完整会让检查按钮从此不被信任。
        # 只有「上游说有评论、本地却一条内容都没有」才是值得追究的：开关未知时
        # 它同样是「说不清」，已知且为关才是确凿空洞。
        def _confirmed(it: dict) -> bool:
            return bool(it.get("comments_fetched") or it.get("issue_comments"))

        iholes = []
        unmarked = []
        for it in issues:
            if not isinstance(it, dict) or _confirmed(it):
                continue
            if (it.get("comments") or 0) > 0:
                iholes.append(it.get("number"))
            else:
                unmarked.append(it.get("number"))

        if iholes and known_skip is None:
            # 与 pr_details 同理：有评论却没内容，可能是 --skip-details 也可能是失败
            items["issue_comments"] = _item(
                "issue_comments", local=len(issues) - len(iholes), status=ST_UNKNOWN,
                unknown_cause=UC_LEGACY,
                reason=(f"{len(iholes)} 个 Issue 有评论却没有内容，而本包没有记录"
                        "当时的 --skip-details 参数，无法判断是跳过还是没抓到"),
                hint="用新版本重导一次会写入该参数并补齐评论",
            )
        else:
            if iholes:
                reason = f"{len(iholes)} 个 Issue 有评论但没抓到（comments_fetched=false）"
            elif unmarked:
                # 说清「为什么没标记也算完整」，否则用户看到 missing=0 却reason 空会疑惑
                reason = (f"全部 Issue 的评论都已确认（其中 {len(unmarked)} 条没有成功标记，"
                          "但上游评论数为 0，无需抓取）")
            else:
                reason = "全部 Issue 的评论都已确认"
            items["issue_comments"] = _item(
                "issue_comments", local=len(issues) - len(iholes),
                status=ST_INCOMPLETE if iholes else ST_COMPLETE,
                reason=reason,
                missing=[str(n) for n in iholes],
            )

    commits = data.get("commits") or []
    if known_skip is True:
        items["commit_diffs"] = _item("commit_diffs", local=len(commits), status=ST_SKIPPED,
                                      reason="导出时用了 --skip-details，本轮本就不抓 commit diff")
    else:
        # has_diff / files 任一为真即「抓到过」；两者皆空说明上轮失败或超预算。
        # 与 pr_details 同理：这些条目在旧包里既可能是「跳过」也可能是「失败」，
        # 只有跳过开关已知且为关时才敢判 incomplete。
        choles = [c.get("sha") for c in commits if isinstance(c, dict)
                  and not c.get("has_diff") and not c.get("files")]
        if choles and known_skip is None:
            items["commit_diffs"] = _item(
                "commit_diffs", local=len(commits) - len(choles), status=ST_UNKNOWN,
                unknown_cause=UC_LEGACY,
                reason=(f"{len(choles)} 条 commit 没有 diff，而本包没有记录当时的"
                        "--skip-details 参数，无法判断是跳过、失败还是超预算"),
                hint="用新版本重导一次会写入该参数并补齐 commit diff",
            )
        else:
            items["commit_diffs"] = _item(
                "commit_diffs", local=len(commits) - len(choles),
                status=ST_INCOMPLETE if choles else ST_COMPLETE,
                reason=(f"{len(choles)} 条 commit 没有 diff（抓取失败或超出 --max-commit-diffs 预算）"
                        if choles else "本轮 commit 的 diff 都已抓到"),
                missing=[s for s in choles if s],
                hint=("调大 --max-commit-diffs 再导一次" if choles else ""),
                fix_param=("max_commit_diffs" if choles else ""),
                fix_value=(len(commits) if choles else None),
            )

    # -- 文件 --
    # 判据顺序很重要：先判「确凿」（树被截断 / 明确跳过 / 没有缺失），
    # 再判两个「分母不可信」的情形。反过来会把已经确凿的截断也说成「判不了」。
    f = facts["files"]
    if f["tree_truncated"]:
        items["files"] = _item("files", local=f["tree_blobs"], status=ST_INCOMPLETE,
                               reason="文件树被 GitHub 截断（tree.truncated=true），大仓需改用分目录拉取")
    elif f["text_skipped"]:
        items["files"] = _item("files", local=f["tree_blobs"], status=ST_SKIPPED,
                               reason="导出时用了 --no-contents，只保留文件树")
    elif f["expect_text"] == 0 and f["tree_blobs"] > 0 and sd["include_contents"] is not False:
        # 「应有 0 个文本、却有 N 个 blob」= 阈值把所有文件都筛掉了（例如
        # `--max-file-bytes 1`）。这不是「全都有」，而是「一个都没资格被缓存」——
        # 以前它落进下面的 `not missing_text` 分支（missing_text 也是空），
        # 被判成 complete，报告里写「文本 0 / 应有 0」却盖了「完整」的章。
        # 只有 include_contents 明确为假才是 skipped（那已被 text_skipped 接走）。
        # **这条必须排在 `not missing_text` 之前**，否则永远走不到。
        items["files"] = _item(
            "files", local=f["contents"], remote=f["expect_text"], status=ST_UNKNOWN,
            unknown_cause=UC_LEGACY,
            reason=(f"文件树有 {f['tree_blobs']} 个 blob，但按当时的 --max-file-bytes "
                    "阈值没有任何文本符合缓存条件，实际文本覆盖为 0"),
            hint="确认 --max-file-bytes 是否设得过小；重导一次即可缓存正文",
        )
    elif not f["missing_text"]:
        items["files"] = _item("files", local=f["contents"], remote=f["expect_text"],
                               status=ST_COMPLETE,
                               reason=f"文本 {f['contents']} / 应有 {f['expect_text']}，树 {f['tree_blobs']} 项")
    elif f["contents"] == 0 and sd["include_contents"] is None:
        # 一个文本都没有 + 开关未知：最可能就是 --no-contents 导出。
        # 这条**必须排在 file_bytes 之前**：两者都「不知道」，但这句更能说明
        # 「为什么一个都没有」，用户照着就能判断该不该重导。
        items["files"] = _item(
            "files", local=f["contents"], remote=f["expect_text"], status=ST_UNKNOWN,
            unknown_cause=UC_LEGACY,
            reason=("包里一个文本都没有缓存，但本包没有记录当时的 --no-contents 参数，"
                    "无法判断是主动跳过还是没抓到"),
            hint="用新版本重导一次会写入该参数并补齐文本",
        )
    elif sd["file_bytes"] is None:
        # 阈值未知 →「应当缓存几个」这个分母本身就是猜的，不能拿它判缺。
        # **有意偏保守**：即使 include_contents 已知为真（--no-contents 已排除），
        # 「这个文本确实不在包里」虽是事实，但「它本来该不该缓存」取决于阈值
        # （默认 400KB，大文件本来就不缓存）。贸然判缺会冤枉一批正常包，
        # 所以这里宁可说「判不了」——误报不缺比误报缺安全。
        items["files"] = _item(
            "files", local=f["contents"], remote=f["expect_text"], status=ST_UNKNOWN,
            unknown_cause=UC_LEGACY,
            reason=(f"有 {len(f['missing_text'])} 个文本没缓存，但本包没有记录当时的"
                    "--max-file-bytes 阈值，无法判断哪些本就该跳过"),
            hint="用新版本重导一次会写入该阈值并补齐文本",
        )
    else:
        items["files"] = _item("files", local=f["contents"], remote=f["expect_text"],
                               status=ST_INCOMPLETE,
                               reason=f"应当缓存 {f['expect_text']} 个文本，实际只有 {f['contents']} 个",
                               missing=f["missing_text"])

    # -- 图片 --
    # `assets_skipped` 只认「开关已知且为真」；旧包没记录 no_assets 时，
    # 「有图却没下」与「--no-assets」在数据上不可区分，只能 unknown。
    # 但 `assets/` 里只要有文件，就证明本轮开过下载 —— 缺的就是真缺。
    #
    # **两项各自独立判**：`images`（仓库树内图）与 `body_images`（正文外链图）
    # 是两份不同的数据，缺失也各算各的。若把两者绑在同一个 if 里，只要任一项有缺
    # 就会同时改成 unknown —— 那会把「仓库里本来就 0 张图」这种**不依赖任何开关的
    # 正向结论**也判成「判不了」，正是本 PR 要修的「把知道说成不知道」。
    im = facts["images"]

    def _image_item(key: str, total: int, missing: list, label: str,
                    fill_reason: str) -> dict:
        """按同一套证据分级构造 images / body_images 之一。

        顺序：明确跳过 → 无缺失（正向结论，直接 complete）→ 开关未知且 assets 空
        （说不清是跳过还是没下）→ 确凿缺失。
        """
        if im["assets_skipped"]:
            # local 记**真实张数**而不是 0：0 会被读成「一张都没有」，
            # 而这里的事实是「有 N 张、按 --no-assets 没下载」。
            return _item(key, local=total, status=ST_SKIPPED,
                         reason="导出时用了 --no-assets，图片本就没下载")
        if not missing:
            # remote 留空：图片没有「远端总数」这个基准（远端树里的图片数不等于
            # 正文外链图数），拿 total 顶上等于替远端背书。只报自己知道的。
            return _item(key, local=total, status=ST_COMPLETE,
                         reason=f"{label} {total} 张全部就位")
        if sd["no_assets"] is None and not im["assets_present"]:
            return _item(
                key, local=total - len(missing), remote=total, status=ST_UNKNOWN,
                unknown_cause=UC_LEGACY,
                reason=(f"有 {len(missing)} 张{label}不在本地，而 assets/ 是空的、"
                        "本包也没有记录当时的 --no-assets 参数，无法判断是跳过还是没下"),
                hint="用新版本重导一次会写入该参数并补齐图片",
            )
        return _item(key, local=total - len(missing), remote=total, status=ST_INCOMPLETE,
                     reason=fill_reason, missing=missing)

    items["images"] = _image_item(
        "images", im["repo_images"], im["missing_repo"], "仓库图片",
        f"{len(im['missing_repo'])} 张仓库图片缺失或与索引 sha 不符",
    )
    items["body_images"] = _image_item(
        "body_images", im["body_images"], im["missing_body"], "正文外链图",
        f"{len(im['missing_body'])} 张正文外链图缺失（meta.image_map 指向的文件不存在）",
    )

    # -- 历史断链：纯离线，永远不会因远端前进而变红 --
    reached, gaps, at_root, broken_tip = facts["history"]
    if broken_tip:
        # 记了 tip、包里却没有它的记录 —— 包自身坏了，是确凿的不完整。
        # 不给 fix_param：重导也未必修得好，先让人知道包坏了更重要。
        items["commits"] = _item(
            "commits", local=reached, status=ST_INCOMPLETE,
            reason=(f"包里记录了主干 tip {broken_tip[:8]}，但本地没有这条提交的记录，"
                    "包不完整"),
            missing=[broken_tip],
            hint="重新导出一次；若反复出现，检查 commits.js 与 graph.js 是否被单独改过",
        )
    elif not facts["local_tip"]:
        items["commits"] = _item("commits", local=facts["counts"]["commits"], status=ST_UNKNOWN,
                                 reason="包里没有可定位的主干 tip，无法判断历史是否完整",
                                 unknown_cause=UC_PACKAGE)
    elif gaps:
        items["commits"] = _item(
            "commits", local=reached, status=ST_INCOMPLETE,
            reason=(f"沿父链回溯到 {reached} 条后断链（{len(gaps)} 个父提交不在包内），"
                    "中间有洞"),
            missing=gaps,
            hint="加大 --max-commits 并多导几轮（缓存会累积，不会重下已有内容）",
        )
    else:
        items["commits"] = _item(
            "commits", local=reached, status=ST_COMPLETE,
            reason=(f"历史回溯 {reached} 条，已到达根提交" if at_root
                    else f"历史回溯 {reached} 条，父链无断点"),
        )

    return items


def _offline_remote_items(facts: dict) -> dict:
    """离线时，那五项**只靠远端总数才能判定**的条目也要出现。

    这五项（PR / Issue / Tag / Release / 分支）只在 `apply_remote_totals()` 里
    生成，离线路径不调用它 —— 于是它们**整个缺席**，`summarize()` 只看得到 8 条
    全绿的本地条目，总状态就判成 `complete`，`export.py` 随即给出退出码 0。
    这就是 P0-2：报告一边说「没有联网，远端是否新增未知」，一边宣告检查通过。

    四态纪律在这里的落法：
      - 联网才能知道的 → `unknown` + `UC_REMOTE`，**绝不拿本地条数顶上**；
      - `--no-branches` 是**已知的主动跳过**，判 `skipped` 而不是 `unknown` ——
        「把知道的事说成不知道」与「把不知道说成知道」同样是谎报。
    """
    sd = _self_description({"limits": facts.get("limits") or {},
                            "options": facts.get("options") or {}})
    sd.update(facts.get("self_description") or {})
    counts = facts.get("counts") or {}
    items = {}
    for key in ("prs", "issues", "tags", "releases", "branches"):
        local = counts.get(key, 0)
        if key == "branches" and sd["no_branches"] is True:
            items[key] = _item(
                key, local=local, status=ST_SKIPPED,
                reason="导出时用了 --no-branches，分支数据本就没导")
            continue
        items[key] = _item(
            key, local=local, remote=None, status=ST_UNKNOWN,
            unknown_cause=UC_REMOTE,
            reason="本次没有联网，无法判断远端是否新增",
            hint="联网后再检查一次即可确认")
    return items


# ---------------------------------------------------------------- 远端总数

# 一条 GraphQL 查询拿全 6 项总数：GraphQL 只花 1 个配额点，REST 每个端点各 1 次。
# **issues 只能用 GraphQL**：REST `/issues` 是游标分页（`after=…`），实测响应里
# 没有 `Link: … rel="last"`，靠它算总数会静默拿到「不知道」。
_REMOTE_TOTALS_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    issues { totalCount }
    pullRequests { totalCount }
    releases { totalCount }
    tags: refs(refPrefix: "refs/tags/") { totalCount }
    branches: refs(refPrefix: "refs/heads/") { totalCount }
    defaultBranchRef { target { ... on Commit { history { totalCount } } } }
  }
}
"""


def _header(headers: dict, name: str) -> str:
    """大小写不敏感地取响应头。

    `http_get` 返回的是 `dict(resp.headers)`，键的大小写由服务端决定
    （实测是 `Link`），不能假设小写。
    """
    low = name.lower()
    for k, v in (headers or {}).items():
        if str(k).lower() == low:
            return str(v)
    return ""


def last_page_from_link(link_header: str) -> int | None:
    """从 `Link: <…&page=7>; rel="last"` 里取出最后一页页号。

    取不到返回 None —— **绝不猜**。调用方拿到 None 时该项只能记 unknown。
    """
    if not link_header:
        return None
    for part in link_header.split(","):
        if 'rel="last"' not in part and "rel=last" not in part:
            continue
        m = re.search(r"[?&]page=(\d+)", part)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                return None
    return None


def probe_remote_totals(repo: str, token: str) -> dict:
    """拿远端「当前一共有多少」，返回 {key: 数量或 None}。

    GraphQL 优先（1 个点拿全 6 项）。失败时 REST `Link` 兜底，逐项降级：
    拿不到的项留 None，**不拿本地条数顶上**——那会把「不知道」伪装成「完整」。
    """
    owner, _, name = (repo or "").partition("/")
    totals = {
        "commits": None, "prs": None, "issues": None,
        "tags": None, "releases": None, "branches": None,
    }
    if owner and name:
        try:
            obj = ex.graphql_post(token, _REMOTE_TOTALS_QUERY,
                                  {"owner": owner, "name": name})
            node = ((obj or {}).get("data") or {}).get("repository") or {}
            if node:
                totals["issues"] = _tc(node.get("issues"))
                totals["prs"] = _tc(node.get("pullRequests"))
                totals["releases"] = _tc(node.get("releases"))
                totals["tags"] = _tc(node.get("tags"))
                totals["branches"] = _tc(node.get("branches"))
                dbr = node.get("defaultBranchRef") or {}
                target = dbr.get("target") or {}
                totals["commits"] = _tc((target.get("history") or {}))
                return totals
        except Exception as e:  # noqa: BLE001 - 降级到 REST，不中断检查
            ex.log(f"  [warn] 检查: GraphQL 取远端总数失败（改用 REST 兜底）: {e}")

    totals.update(_rest_totals(repo, token))
    return totals


def _tc(block) -> int | None:
    """GraphQL `{ totalCount: N }` → N；结构不对返回 None。"""
    if not isinstance(block, dict):
        return None
    v = block.get("totalCount")
    return int(v) if isinstance(v, int) else None


# REST 兜底：每项发一次 per_page=1 请求读 `Link` 的最后一页。
# issues 端点没有 rel="last"（游标分页），因此**不在兜底清单里**——它只能靠 GraphQL。
_REST_TOTAL_ENDPOINTS = {
    "commits": "/repos/{repo}/commits?sha={branch}",
    "prs": "/repos/{repo}/pulls?state=all",
    "tags": "/repos/{repo}/tags",
    "releases": "/repos/{repo}/releases",
    "branches": "/repos/{repo}/branches",
}


def _rest_totals(repo: str, token: str, branch: str = "") -> dict:
    """逐项读 `Link: rel="last"` 的页号当作总数。拿不到的项保持 None。"""
    out = {}
    for key, path in _REST_TOTAL_ENDPOINTS.items():
        url = ex.API + path.format(repo=repo, branch=branch or "HEAD")
        sep = "&" if "?" in url else "?"
        try:
            _, headers = ex.http_get(f"{url}{sep}per_page=1", token)
            page = last_page_from_link(_header(headers, "Link"))
            out[key] = page  # per_page=1 时最后一页页号就是条数
        except Exception as e:  # noqa: BLE001 - 单项失败不影响其它项
            ex.log(f"  [warn] 检查: REST 探测 {key} 总数失败: {e}")
            out[key] = None
    return out


# ---------------------------------------------------------------- 合并判定

# 「条数类」条目 → limits 里对应的上限字段名。上限为 0 表示不限。
_COUNT_LIMIT_KEYS = {
    "prs": "prs",
    "issues": "issues",
    "tags": "tags",
    "releases": "tags",      # releases 与 tags 共用 --max-tags
    "branches": "branches",
}


def _limit_hit(limits: dict, key: str, local: int) -> bool:
    """本地条数是否正好撞在上限上（= 极可能是因为上限被截断）。"""
    field = _COUNT_LIMIT_KEYS.get(key)
    if not field:
        return False
    limit = limits.get(field)
    if not isinstance(limit, int) or limit <= 0:
        return False          # 0 / 缺失 = 不限，不作为「撞上限」的证据
    return local >= limit


def apply_remote_totals(items: dict, totals: dict, facts: dict) -> dict:
    """把远端总数并进离线条目，得到最终状态（就地修改并返回 items）。

    合并规则（顺序很重要）：
    1. 离线已经判成 `incomplete` 的**不要被覆盖** —— 断链、空洞是比条数更硬的证据；
    2. 用户主动跳过的保持 `skipped`；
    3. 远端拿不到（None）→ `unknown`，**绝不拿本地条数顶上**；
    4. 本地 ≥ 远端 → `complete`；
    5. 本地 < 远端 → `incomplete`，并区分「撞上限」与「就是少」。
    """
    limits = facts.get("limits") or {}
    options = facts.get("options") or {}
    # `self_description` 以 facts 里那份为准；缺键时用 facts 的 limits / options
    # 现算补上。手工构造的 facts（测试、外部调用方）常常只给 options 而不给
    # self_description，少了任何一键都会让三态判断直接 KeyError。
    sd = _self_description({"limits": limits, "options": options})
    sd.update(facts.get("self_description") or {})

    for key in ("prs", "issues", "tags", "releases", "branches"):
        local = facts["counts"].get(key, 0)
        remote = totals.get(key)
        current = items.get(key)

        if key == "branches":
            # 三态：`--no-branches` 是主动跳过，但旧包没记录这个开关时，
            # `branches=[]` 与「被 --max-branches 截断」在数据上不可区分 ——
            # 判「漏了」并建议调 --max-branches 就是 P1-4 那类误报。
            no_branches = sd["no_branches"]
            if no_branches is True:
                items[key] = _item(key, local=local, remote=remote, status=ST_SKIPPED,
                                   reason="导出时用了 --no-branches，分支数据本就没导")
                continue
            if no_branches is None and local == 0:
                items[key] = _item(
                    key, local=local, remote=remote, status=ST_UNKNOWN,
                    unknown_cause=UC_LEGACY,
                    reason=("包里一个分支都没有，而本包没有记录当时的 --no-branches 参数，"
                            "无法判断是主动跳过还是没导到"),
                    hint="用新版本重导一次会写入该参数并补齐分支",
                )
                continue
        if current is not None and current["status"] == ST_INCOMPLETE:
            # 已经有了更硬的证据（目前只可能是别的规则判的），补上远端数就够
            current["remote"] = remote
            continue

        if remote is None:
            items[key] = _item(
                key, local=local, remote=None, status=ST_UNKNOWN,
                unknown_cause=UC_REMOTE,
                reason="拿不到远端总数（GraphQL 与 REST 兜底都没给出数字），无法判断是否完整",
            )
            continue

        if local >= remote:
            items[key] = _item(key, local=local, remote=remote, status=ST_COMPLETE,
                               reason=f"本地 {local} / 远端 {remote}，齐")
            continue

        gap = remote - local
        limit_field = _COUNT_LIMIT_KEYS.get(key)
        if _limit_hit(limits, key, local):
            limit_val = limits.get(limit_field)
            items[key] = _item(
                key, local=local, remote=remote, status=ST_INCOMPLETE,
                reason=f"撞上限：--max-{limit_field.replace('_', '-')}={limit_val}，"
                       f"远端共 {remote}，少 {gap}",
                hint=f"把该上限调到 {remote}（或 0=全部）再导一次；增量不会重下已有内容",
                fix_param=limit_field,
                fix_value=remote,
            )
        else:
            # 状态保持 incomplete：`本地 < 远端` 本身是硬证据，与有没有记上限无关。
            # 但「当前上限没撞到」是一句**断言了不知道的事**的话 —— 包没记录上限时
            # 只能如实说「无法确认是否撞上限」。
            # `limit_field` 为空说明这一项根本没有对应的上限开关，
            # 此时「当前上限没撞到」同样是无依据的断言（当前不可达，
            # 但改成 unknown 文案更安全，也不依赖 _COUNT_LIMIT_KEYS 的完整性）。
            limit_known = (isinstance(limits.get(limit_field), int)
                           if limit_field else False)
            tail = ("（当前上限没撞到，可能是多轮之间新增的）" if limit_known
                    else "（包里没记录当时的上限，无法确认是否撞上限）")
            items[key] = _item(
                key, local=local, remote=remote, status=ST_INCOMPLETE,
                reason=f"本地 {local} / 远端 {remote}，少 {gap}{tail}",
                hint="再导出一轮即可追平；增量不会重下已有内容",
                fix_param=limit_field if limit_field else "",
                fix_value=remote,
            )

    # commits 单独处理：离线判的是「历史有没有断」，远端比的是「有没有落后」
    local_c = facts["counts"].get("commits", 0)
    remote_c = totals.get("commits")
    cur = items.get("commits")
    if cur is not None and cur["status"] == ST_INCOMPLETE:
        # 断链是硬证据，保留；把远端数字补上便于阅读
        cur["remote"] = remote_c
    elif cur is not None and cur["status"] == ST_UNKNOWN:
        # 离线已经判过「判不了」（例如包里没有可定位的主干 tip，UC_PACKAGE）：
        # **保留原成因与 reason**，只补远端数字。
        # 以前这里会被下面的 `remote_c is None` 重建，把成因改写成 UC_REMOTE，
        # 于是 brief 建议「联网再检查」——而「包内没有 tip」联网永远解决不了，
        # reason 还会断言「离线已确认历史无断链」，与离线的原话直接打架。
        cur["remote"] = remote_c
    elif remote_c is None:
        items["commits"] = _item(
            "commits", local=local_c, remote=None, status=ST_UNKNOWN,
            unknown_cause=UC_REMOTE,
            reason="拿不到远端提交总数，无法判断是否追平（离线已确认历史无断链）",
        )
    elif local_c >= remote_c:
        items["commits"] = _item(
            "commits", local=local_c, remote=remote_c, status=ST_COMPLETE,
            reason=(cur["reason"] if cur else "") + f"；本地 {local_c} / 远端 {remote_c}，已追平",
        )
    else:
        items["commits"] = _item(
            "commits", local=local_c, remote=remote_c, status=ST_INCOMPLETE,
            reason=f"落后远端 {remote_c - local_c} 条（本地 {local_c} / 远端 {remote_c}）",
            hint="再导出一轮会从 HEAD 往回补齐；缓存无限累积，旧提交不会丢",
            fix_param="max_commits",
            fix_value=remote_c,
        )
    return items


# ---------------------------------------------------------------- 三路差集

# compare 的单次返回上限：实测 `commits[]` 最多 250 条、且支持 per_page/page 翻页。
# 这里按每页 100 条翻 5 页 = 500 条封顶 —— 本地落后 500 条以上时「再导一轮」
# 本来就是唯一合理建议，列清单没有意义，只报数字。
COMPARE_PER_PAGE = 100
COMPARE_MAX_PAGES = 5


def diff_commits(repo: str, token: str, base_sha: str, head_ref: str) -> dict:
    """用 compare 列出「远端有、本地没有」的提交。

    为什么用 compare 而不是翻 commits 列表：compare 的 `total_commits` 精确，
    且 `commits[]` 直接就是要的那段区间；再配合 `per_page/page` 翻页即可。
    compare 的 `commits[]` 不含 merge 的**两侧**全量，但对「本地 tip → 远端 HEAD」
    这条主干线足够。

    返回 {missing, missing_count, truncated, capped, cap, ahead_by, status}；
    出错时 `error` 字段带上原因，调用方据此把该项记成 unknown。

    两种「不全」必须分开（它们给用户的信息完全不同）：

    - ``capped``：翻到**单次比对上限**（``COMPARE_MAX_PAGES × COMPARE_PER_PAGE``）
      还没翻完 —— 真实缺口**可能更多**，报告不能说「正好 500 条」；
    - ``MISSING_KEEP`` 展示裁剪：清单只列前 50 条，但总数是准的。

    ``truncated`` 是两者的**总开关**（这份清单不完整），保留它是为了不改变
    ``apply_diffs`` 既有的读法。
    """
    if not base_sha or not head_ref:
        return {"missing": [], "missing_count": 0, "truncated": False,
                "capped": False, "error": "缺少比对基准"}
    if base_sha == head_ref:
        return {"missing": [], "missing_count": 0, "truncated": False, "capped": False,
                "ahead_by": 0, "status": "identical"}
    collected: list = []
    total = None
    ahead = None
    state = None
    capped = False
    for page in range(1, COMPARE_MAX_PAGES + 1):
        url = (f"{ex.API}/repos/{repo}/compare/"
               f"{urllib.parse.quote(base_sha)}...{urllib.parse.quote(head_ref)}"
               f"?per_page={COMPARE_PER_PAGE}&page={page}")
        try:
            raw, _ = ex.http_get(url, token)
        except Exception as e:  # noqa: BLE001 - 单项失败不影响其它条目
            # 这里也置 `capped=True`，但它的语义是「没翻完」而不是「达页上限」。
            # 当前不会被文案读到（apply_diffs 的 error 分支优先，且要求 not missing），
            # 只为让 truncated 为真。**若将来放宽 error 分支，必须先把这两个
            # 语义拆成不同字段**，否则报告会同时出现「比对失败」和「已达比对上限」。
            return {"missing": collected,
                    "missing_count": total if total is not None else len(collected),
                    "truncated": True, "capped": True,
                    "cap": COMPARE_PER_PAGE * COMPARE_MAX_PAGES, "error": str(e)}
        batch = [c for c in (raw.get("commits") or []) if isinstance(c, dict)]
        if total is None:
            total = raw.get("total_commits")
            ahead = raw.get("ahead_by")
            state = raw.get("status")
        collected.extend(c.get("sha") for c in batch if c.get("sha"))
        if len(batch) < COMPARE_PER_PAGE:
            break
        if total is not None and len(collected) >= total:
            break
    else:
        # for 循环自然耗尽 = 每一页都满、还没被 break 掉 = 达单次比对上限。
        # 以前这里什么都不做，于是 total 缺失时 declared == len(missing)，
        # 下面那条 `len(missing) < declared` 恒假 → 静默少报（P1-5）。
        capped = True
    # 去重（compare 分页偶尔在边界上重复一条）
    seen: set = set()
    missing = []
    for sha in collected:
        if sha and sha not in seen:
            seen.add(sha)
            missing.append(sha)
    declared = total if isinstance(total, int) else len(missing)
    truncated = capped or len(missing) < declared
    return {
        "missing": missing,
        "missing_count": declared,
        "truncated": truncated,
        "capped": capped,
        "cap": COMPARE_PER_PAGE * COMPARE_MAX_PAGES,
        "ahead_by": ahead,
        "status": state,
    }


def fetch_tree_at(repo: str, token: str, ref: str) -> dict | None:
    """取某个 ref 的完整文件树。

    **基准必须是本地导出时的 tip**，不是远端 HEAD：拿远端 HEAD 去比本地，
    只要远端往前推一次，本地就「少了一堆文件」——那是假缺失，用户会被误导。
    取不到返回 None（调用方记 unknown）。
    """
    if not ref:
        return None
    url = (f"{ex.API}/repos/{repo}/git/trees/"
           f"{urllib.parse.quote(ref)}?recursive=1")
    try:
        raw, _ = ex.http_get(url, token)
    except Exception as e:  # noqa: BLE001
        ex.log(f"  [warn] 检查: 取远端文件树失败: {e}")
        return None
    if not isinstance(raw, dict):
        return None
    return {"tree": raw.get("tree") or [], "truncated": bool(raw.get("truncated"))}


def _skipped_dir(path: str) -> bool:
    """与导出口径一致：这些目录不参与文件/图片统计。"""
    return any(path.startswith(p) or f"/{p}" in f"/{path}" for p in ex.SKIP_DIR_PREFIX)


def diff_remote_tree(remote_tree: dict, facts: dict) -> dict:
    """远端树 vs 本地树：谁多谁少，以及图片的对应情况。

    注意方向：会话里的「缺」指的是**远端有、本地没有**（该导没导）。
    「本地有、远端没有」通常是上游删了，只作提示，不算不完整。
    """
    tree = [t for t in (remote_tree.get("tree") or []) if isinstance(t, dict)]
    remote_blobs = {
        t["path"] for t in tree
        if t.get("type") == "blob" and t.get("path") and not _skipped_dir(t["path"])
    }
    local_paths = facts["files"]["paths"]
    remote_truncated = bool(remote_tree.get("truncated"))

    missing = sorted(remote_blobs - local_paths)
    extra = sorted(local_paths - remote_blobs)

    remote_imgs = {
        t["path"] for t in tree
        if t.get("type") == "blob" and t.get("path")
        and Path(t["path"]).suffix.lower() in ex.IMAGE_EXT
        and not _skipped_dir(t["path"])
    }
    local_imgs = set()
    for t in (facts["data"].get("files") or {}).get("tree") or []:
        if not isinstance(t, dict) or t.get("type") != "blob" or not t.get("path"):
            continue
        if Path(t["path"]).suffix.lower() in ex.IMAGE_EXT:
            local_imgs.add(t["path"])

    return {
        "remote_blobs": len(remote_blobs),
        "remote_truncated": remote_truncated,
        "missing_paths": missing,
        "extra_paths": extra,
        "missing_images": sorted(remote_imgs - local_imgs),
    }


def apply_diffs(items: dict, facts: dict, diffs: dict) -> dict:
    """把三路差集的**具体清单**并进条目（只在确凿时才覆盖原因文案）。"""
    # -- commits：compare 给出具体缺哪几条 --
    commit_diff = diffs.get("commits") or {}
    cur = items.get("commits")
    if commit_diff.get("error"):
        # compare 失败：只降级到「拿不到清单」，不推翻已有的条数结论
        if cur is not None and cur["status"] == ST_COMPLETE and not commit_diff.get("missing"):
            items["commits"] = _item(
                "commits", local=cur["local"], remote=cur.get("remote"), status=ST_UNKNOWN,
                unknown_cause=UC_REMOTE,
                reason=f"远端比对失败，无法确认是否落后：{commit_diff['error']}",
            )
    elif commit_diff.get("missing"):
        missing = commit_diff["missing"]
        total = commit_diff.get("missing_count") or len(missing)
        reason = f"远端比本地多 {total} 条提交"
        # 两种「不全」分开说，但合并进同一个括号（两个相邻括号读起来很碎）：
        #   capped   = 翻到单次比对上限，真实缺口**可能更多**；
        #   展示裁剪 = 清单只列前 N 条，但总数是准的。
        notes = []
        if commit_diff.get("capped"):
            notes.append(f"已达单次比对上限 {commit_diff.get('cap')} 条，实际缺口可能更多")
        if len(missing) > MISSING_KEEP:
            notes.append(f"清单只列出前 {MISSING_KEEP} 条")
        if notes:
            reason += "（" + "；".join(notes) + "）"
        items["commits"] = _item(
            "commits", local=cur["local"] if cur else facts["counts"]["commits"],
            remote=cur.get("remote") if cur else None,
            status=ST_INCOMPLETE, reason=reason, missing=missing,
            hint="再导出一轮会从 HEAD 往回补齐；缓存无限累积，旧提交不会丢",
            fix_param="max_commits",
            fix_value=(cur.get("remote") if cur else None),
        )

    # -- files：远端树有、本地树没有的路径 --
    tree_diff = diffs.get("tree") or {}
    if tree_diff:
        cur_files = items.get("files")
        # 用户主动跳过的项**不许**被远端差集改判成「缺」：`--no-contents` 导出的包，
        # 远端当然有本地没有的文件，那是选项决定的、不是洞。四态纪律②对**所有**
        # 合并路径成立，不只是 apply_remote_totals。
        # 反过来 `unknown → incomplete` 是**允许**的升级：unknown 只是「暂时判不了」，
        # 一旦拿到「远端有、本地没有」的具体路径，那就是确凿证据。
        files_skipped = cur_files is not None and cur_files["status"] == ST_SKIPPED
        if tree_diff.get("missing_paths") and not files_skipped:
            # 数字口径要写清：上面 local/remote 是**文本条数**，这里的
            # remote_blobs 是**全部 blob 数**。以前把后者写成「远端树共 N 个文件」
            # 却不说明它与上一列不是一回事，读者会拿它去比「本地 28」。
            trunc = "（该树已被 GitHub 截断，实际可能更多）" if tree_diff.get("remote_truncated") else ""
            items["files"] = _item(
                "files", local=(cur_files or {}).get("local"),
                remote=(cur_files or {}).get("remote"),
                status=ST_INCOMPLETE,
                reason=f"远端树里 {len(tree_diff['missing_paths'])} 个 blob 本地没有"
                       f"（该树共 {tree_diff['remote_blobs']} 个 blob，与左侧文本条数不是同一口径）"
                       f"{trunc}",
                missing=tree_diff["missing_paths"],
                hint="再导出一轮即可补齐；文件内容按 blob sha 增量，不会重下未变的文件",
            )
        elif cur_files is not None and cur_files["status"] == ST_COMPLETE:
            # 远端树被 GitHub 截断了：拿到的只是**部分**远端树，本地「覆盖了它」
            # 证明不了什么。以前这里照旧追加「全部覆盖」并保持 complete ——
            # 把「只看到一部分」说成「全都在这儿」，正是四态纪律①禁止的事。
            if tree_diff.get("remote_truncated"):
                items["files"] = _item(
                    "files", local=cur_files.get("local"), remote=cur_files.get("remote"),
                    status=ST_UNKNOWN, unknown_cause=UC_REMOTE,
                    reason=("远端文件树被 GitHub 截断，只比对了其中一部分，"
                            "无法确认是否还有本地没导的文件"),
                    hint="换用 git 数据接口重试，或直接重导一轮后再检查",
                )
                cur_files = items["files"]
            else:
                # 本地覆盖了远端全部文件：把「远端有而本地没有 = 0」写清楚。
                # **只对 complete 追加**：`skipped`（没存文本）与 `unknown`（判不了）
                # 都不能说「全部覆盖」——后者是「不知道」，并列在一句里会自相矛盾。
                # **不要**用 remote_blobs 覆盖 local/remote —— 那两个数的口径是
                # 「文本条数」，remote_blobs 是「全部 blob 数」，混着看会得到
                # 「本地 28 / 远端 35」这种自相矛盾的一行。
                cur_files["reason"] = (cur_files.get("reason") or "") + \
                    f"；远端树 {tree_diff.get('remote_blobs')} 个 blob 全部覆盖"
                if tree_diff.get("extra_paths"):
                    cur_files["reason"] += f"（本地另有 {len(tree_diff['extra_paths'])} 个上游已删除的文件）"

        # -- images：远端树里的图片本地缺哪些 --
        cur_img = items.get("images")
        miss_img = tree_diff.get("missing_images") or []
        # 与 files 同理：`skipped` 不许被差集改判成「缺」，但 `unknown` 可以升级。
        img_skipped = cur_img is not None and cur_img["status"] == ST_SKIPPED
        if miss_img and not img_skipped:
            items["images"] = _item(
                "images", local=(cur_img or {}).get("local"),
                remote=(cur_img or {}).get("remote"),
                status=ST_INCOMPLETE,
                reason=f"远端树里有 {len(miss_img)} 张图片本地没有"
                       f"（远端树共 {tree_diff['remote_blobs']} 个 blob）",
                missing=miss_img,
                hint="再导出一轮即可；图片按 blob sha 增量，未变的不重下",
            )
        elif (tree_diff.get("remote_truncated")
              and cur_img is not None and cur_img["status"] == ST_COMPLETE):
            # 与 files 同一条理由：远端树被截断时，「没发现缺图」不等于「图都在」
            items["images"] = _item(
                "images", local=cur_img.get("local"), remote=cur_img.get("remote"),
                status=ST_UNKNOWN, unknown_cause=UC_REMOTE,
                reason="远端文件树被 GitHub 截断，图片只比对了其中一部分，无法确认是否齐全",
            )
    return items


# ---------------------------------------------------------------- 汇总与报告

# 报告 schema 版本。变更记录：
#   1 → 最初版本（12 个条目）
#   2 → 新增 `pr_comments` 条目（PR 对话评论），共 13 个条目。
#       外部工具若按 v1 解析 items 列表，见到不认识的 key 应当忽略而不是报错。
#   3 → 旧包按证据分级判定：新增 `baseline.self_description`（哪些当时的参数
#       能确定读出，未知为 null）与 `items[].unknown_cause`（unknown 的成因，
#       供 brief 给「联网再查」还是「重导一次」）。纯追加字段，外部仍按 key 索引。
SCHEMA_VERSION = 3
# 报告统一放进包里的 log/ 子目录：包根只留 index.html / css / js / data / assets，
# 用户拷包或做目录对照时不会被两个报告文件干扰。log/ 与 data/ 一样是「不进查看器」
# 的旁路目录，`copy_viewer()` 与 `manifest.json` 都不会碰它。
REPORT_DIR = "log"
REPORT_JSON = "full-check.json"
REPORT_MD = "full-check.md"

_STATUS_TEXT = {
    ST_COMPLETE: "完整",
    ST_INCOMPLETE: "不完整",
    ST_UNKNOWN: "无法判断",
    ST_SKIPPED: "已跳过",
}

# 两句话总结在日志里的行首标记 → 颜色级别。
# 用带语义的固定标记（而不是让 gui_core 读正文猜），与 `[检查]` 普通行区分开：
# 普通行一律 info，总结行要黄 / 绿 / 蓝。
_BRIEF_LOG_TAG = {
    "warn": "检查·注意",
    "success": "检查·通过",
    "info": "检查·未知",
}

# 需要用户动手的条目：只有「不完整」这一类（unknown 是判不了，不是要他改什么）。
# render_text() 用它给这些行换 `[检查·注意]` 前缀 → gui_core 判成 warn 上黄色，
# 让十几行里真正要处理的那几条一眼可辨。
_ACTIONABLE = (ST_INCOMPLETE,)


def summarize(items: dict) -> dict:
    """把条目汇总成总状态 + 分组清单。

    总状态优先级：不完整 > 未知 > 完整。
    「未知」不比「完整」高、但比「跳过」高：一项跳过（用户主动）不影响结论，
    一项未知则意味着这个按钮没法给出保证，必须让用户看到。
    """
    order = [k for k in ITEM_ORDER if k in items]
    groups = {ST_INCOMPLETE: [], ST_UNKNOWN: [], ST_SKIPPED: [], ST_COMPLETE: []}
    for key in order:
        groups[items[key]["status"]].append(key)
    if groups[ST_INCOMPLETE]:
        status = ST_INCOMPLETE
    elif groups[ST_UNKNOWN]:
        status = ST_UNKNOWN
    else:
        status = ST_COMPLETE
    return {
        "status": status,
        "incomplete": groups[ST_INCOMPLETE],
        "unknown": groups[ST_UNKNOWN],
        "skipped": groups[ST_SKIPPED],
        "complete": groups[ST_COMPLETE],
    }


# ---------------------------------------------------------------- 两句话总结

# 补拉建议里「参数名 → 界面/命令行怎么写」。用结构化的 fix_param 拼，
# 不从中文 hint 里抠字——那种做法既不可靠也不好测。
# 键要覆盖 _COUNT_LIMIT_KEYS 的取值（prs / issues / tags / branches）
# 与单独处理的 max_commits / max_commit_diffs；**CLI 里的开关都带 max- 前缀**，
# 少写一个前缀就会给出一个根本不存在的参数。
_FIX_LABEL = {
    "prs": "--max-prs",
    "issues": "--max-issues",
    "tags": "--max-tags",
    "branches": "--max-branches",
    "commits": "--max-commits",
    "max_commits": "--max-commits",
    "max_commit_diffs": "--max-commit-diffs",
}


def brief(report: dict) -> dict:
    """给界面用的**两句话总结**。

    用户要的是「漏了就说漏了什么、要调到多少；没漏就一句话夸完」，
    所以这里刻意只出两句，且**没漏的部分一个字都不提**：

    - 有漏（incomplete）：第一句说漏了哪些，第二句说要把什么设到多少；
    - 没漏且完整：一句「全量检查通过，镜像已包含全部内容」；
    - 无法判断：不能说「通过」，也不能说「漏了」，如实说清是哪一半判不了。

    返回 dict 而不是字符串：界面要按 `level` 选提示条颜色（黄 / 绿 / 蓝），
    还要拿 `lines` 逐句写日志。
    """
    items = {i["key"]: i for i in (report.get("items") or [])}
    summary = report.get("summary") or {}
    offline = bool((report.get("baseline") or {}).get("offline_only"))

    bad = [items[k] for k in summary.get("incomplete") or [] if k in items]

    if bad:
        # 第一句：漏了什么。按条目在报告里的顺序说，最多点 5 个，再多就说总数
        names = []
        for it in bad[:5]:
            gap = gap_of(it)
            names.append(f"{it['label']}（缺 {gap} {it['unit']}）" if gap else it["label"])
        more = f" 等 {len(bad)} 项" if len(bad) > 5 else ""
        line1 = f"漏了：{'、'.join(names)}{more}。"

        # 第二句：把什么设到多少。只对**有结构化建议**的项说具体数值；
        # 没有的（图片缺失、详情空洞）说「再导出一轮」，不编造参数。
        fixes = []
        for it in bad:
            param = it.get("fix_param")
            if not param:
                continue
            label = _FIX_LABEL.get(param, "--" + param.replace("_", "-"))
            value = it.get("fix_value")
            if isinstance(value, int) and value > 0:
                fixes.append(f"{label} 设为 {value}")
            elif label not in {f.split(" 设为 ")[0] for f in fixes}:
                fixes.append(f"{label} 调大")
        # 去重保序（多个条目可能指向同一个上限，例如 tag 与 release）
        seen, uniq_fixes = set(), []
        for f in fixes:
            if f not in seen:
                seen.add(f)
                uniq_fixes.append(f)
        # 第二句只给「建议设置」，不要别的说明与括号（用户明确要求）：
        # 形式是「建议 --max-commits 设为 151、--max-prs 设为 29，再导出一次」。
        # 参数名必须能直接对上界面控件与 CLI 开关，不能把它们塞进括号里当备注。
        if uniq_fixes:
            line2 = f"建议 {'、'.join(uniq_fixes)}，再导出一次。"
        else:
            line2 = "建议再导出一次。"
        return {"level": "warn", "lines": [line1, line2], "status": ST_INCOMPLETE}

    if summary.get("status") == ST_UNKNOWN:
        unknown = [items[k] for k in summary.get("unknown") or [] if k in items]
        names = "、".join(i["label"] for i in unknown[:5])
        # 第二句按**成因**给下一步动作，而不是一律说「联网」：
        # 旧包缺的是「当时的参数」，联网再查一百次也查不出来，只能重导。
        # 成因缺失（老报告 / 手工构造的条目）按 UC_REMOTE 处理 —— 那是历史行为。
        causes = {i.get("unknown_cause") or UC_REMOTE for i in unknown}
        need_remote = UC_REMOTE in causes
        need_redo = bool(causes & {UC_LEGACY, UC_PACKAGE})
        if need_remote and need_redo:
            # 两种成因同时出现：合并成**一句通顺的话**，不是两句硬拼
            # （brief 的契约是两句话，第二句里再塞句号读起来像三句）。
            advice = "联网后再检查一次，或用新版本重导一次，即可给出结论。"
        elif need_remote:
            advice = "联网后再检查一次即可给出结论。"
        else:
            advice = "用新版本重导一次后即可给出结论。"
        return {
            "level": "info",
            "lines": [
                f"有 {len(unknown)} 项判不了（{names}），不代表有问题。",
                advice,
            ],
            "status": ST_UNKNOWN,
        }

    if offline:
        # 离线没跟远端比过：**不能**判 complete（那等于替远端背书）。
        # 正常路径下离线报告已经因为五项 `UC_REMOTE` 的 unknown 提前命中上面的
        # unknown 分支，走不到这里；这条兜底服务于手工构造的报告（只含本地条目），
        # 它以前硬写 `ST_COMPLETE`，自己就是一个谎报源。
        unknown_n = len(summary.get("unknown") or [])
        first = ("本地未发现空洞，但本次没有联网，远端是否新增内容未知。"
                 if not unknown_n else
                 f"本地未发现空洞，但本次没有联网：{len(items)} 项里有 {unknown_n} 项"
                 "远端总数没取到，判不了。")
        return {
            "level": "info",
            "lines": [first, "联网后再检查一次即可确认。"],
            "status": ST_UNKNOWN,
        }

    return {
        "level": "success",
        "lines": ["全量检查通过，镜像已包含全部内容。"],
        "status": ST_COMPLETE,
    }


def build_report(facts: dict, items: dict) -> dict:
    """组装最终报告（写盘 + GUI 提示都用这一份）。"""
    summary = summarize(items)
    report = {
        "schema": SCHEMA_VERSION,
        "repo": facts.get("repo"),
        "checked_at": ex.datetime.now(ex.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "baseline": {
            "local_tip": facts.get("local_tip"),
            "remote_head": facts.get("remote_head"),
            "default_branch": facts.get("default_branch"),
            "exported_at": (facts.get("meta") or {}).get("exported_at"),
            "offline_only": bool(facts.get("offline_only")),
            # 报告存档要能自证「这次判定有多少依据」：旧包这几项是 null。
            # 排查「为什么这项说判不了」时不用再去翻包里的 meta。
            "self_description": (facts.get("self_description")
                                 or _self_description(facts.get("meta") or {})),
        },
        "items": [items[k] for k in ITEM_ORDER if k in items],
        "summary": summary,
    }
    # 两句话总结同时进报告与界面：报告存档要能一眼看懂，界面提示条也直接用它
    report["brief"] = brief(report)
    return report


def render_text(report: dict) -> list:
    """渲染成一组日志行（markdown 与 GUI 日志共用同一份文案）。

    每行都以 `[检查]` 开头（问题行用 `[warn] 检查:`）：`gui_core.classify_log_line`
    只看行首固定标记，而这里的正文含仓库名、路径等**上游可控文本**，不能让它
    凭字面猜级别（issue #28 的教训）。
    """
    lines = []
    b = report.get("baseline") or {}
    lines.append(f"[检查] 仓库 {report.get('repo') or '（未知）'}")
    if b.get("offline_only"):
        lines.append("[检查] 离线模式：只查包自身的空洞与历史断链，不联网比对远端")
    else:
        lines.append(f"[检查] 基准：本地 tip {short(b.get('local_tip'))}，"
                     f"远端 HEAD {short(b.get('remote_head')) or '（取不到）'}")
    for it in report.get("items") or []:
        label, unit = it["label"], it["unit"]
        left = it.get("local")
        right = it.get("remote")
        nums = ""
        if left is not None and right is not None:
            nums = f"本地 {left} / 远端 {right} {unit}"
        elif left is not None:
            nums = f"本地 {left} {unit}"
        status = _STATUS_TEXT.get(it["status"], it["status"])
        reason = it.get("reason") or ""
        prefix = "[检查·注意]" if it["status"] in _ACTIONABLE else "[检查]"
        lines.append(f"{prefix} {label}  {status}  {nums}  {reason}".rstrip())
        for hint in [it.get("hint")] if it.get("hint") else []:
            lines.append(f"[检查]    ↳ {hint}")
    # 收尾用「两句话总结」而不是又一段结论：用户要的是「漏了什么 / 调到多少」
    # 或一句「通过」，不是让人自己从上面十几行里拼结论。
    # 行首用带语义的变体 `[检查·注意|通过|未知]`，gui_core 据此上黄/绿/蓝 ——
    # 级别由固定标记决定，不让关键词去读正文（issue #28 的教训）。
    notice_tag = _BRIEF_LOG_TAG.get((report.get("brief") or {}).get("level"), "检查")
    for line in (report.get("brief") or {}).get("lines") or []:
        lines.append(f"[{notice_tag}] {line}")
    return lines


def short(sha) -> str:
    return (str(sha)[:8] if sha else "")


def gap_of(entry: dict) -> int:
    """该条目「缺多少」。

    优先用显式清单（compare 给的具体 sha / 具体路径），否则退回
    `远端 - 本地` 的差值 —— 条数类条目（PR / Issue / Tag …）本来就没有清单，
    只看 `missing_count` 会渲染成「缺 0 个」这种自相矛盾的字。
    """
    count = entry.get("missing_count") or 0
    if count:
        return count
    local, remote = entry.get("local"), entry.get("remote")
    if isinstance(local, int) and isinstance(remote, int) and remote > local:
        return remote - local
    return len(entry.get("missing") or [])


def _md_table(items: list) -> list:
    out = ["| 项目 | 状态 | 本地 | 远端 | 说明 |", "| --- | --- | ---: | ---: | --- |"]
    for it in items:
        out.append(
            "| {label} | {status} | {local} | {remote} | {reason} |".format(
                label=it["label"],
                status=_STATUS_TEXT.get(it["status"], it["status"]),
                local="—" if it.get("local") is None else it["local"],
                remote="—" if it.get("remote") is None else it["remote"],
                reason=(it.get("reason") or "").replace("|", "\\|"),
            )
        )
    return out


def render_markdown(report: dict) -> str:
    """给人读的报告：结论 → 明细表 → 缺失清单 → 怎么补。"""
    summary = report.get("summary") or {}
    b = report.get("baseline") or {}
    items = report.get("items") or []
    bad = [i for i in items if i["status"] == ST_INCOMPLETE]

    lines = [f"# 镜像完整性检查 · {report.get('repo') or '未知仓库'}", ""]
    offline = bool(b.get("offline_only"))
    brief_data = report.get("brief") or {}
    verdict = _STATUS_TEXT.get(summary.get("status"), summary.get("status"))
    if offline and summary.get("status") == ST_COMPLETE:
        # 离线模式没跟远端比过：不许写成「完整」
        verdict = "本地未发现空洞（未联网）"
    elif offline and summary.get("status") == ST_UNKNOWN:
        # 离线时「无法判断」是**常态**（远端总数一个都没取到），把成因写进结论，
        # 否则读者会以为包里真有问题。
        verdict = "未联网，判不了（本地未发现空洞）"
    lines.append(f"**结论：{verdict}**")
    # 两句话总结放在最上面：存到 log/ 里的报告也要能一眼看懂
    if brief_data.get("lines"):
        lines.append("")
        for line in brief_data["lines"]:
            lines.append(f"> {line}")
    if bad:
        lines.append("")
        lines.append("需要补拉的项：" + "、".join(i["label"] for i in bad))
    lines += [
        "",
        f"- 检查时间：{report.get('checked_at')}",
        f"- 导出时间：{b.get('exported_at') or '—'}",
        f"- 本地主干 tip：`{b.get('local_tip') or '—'}`",
        f"- 远端 HEAD：`{b.get('remote_head') or '（未取到）'}`",
        f"- 模式：{'离线（未联网）' if b.get('offline_only') else '联网比对'}",
        "",
        "## 明细",
        "",
    ]
    lines += _md_table(items)
    lines.append("")

    if bad:
        lines += ["## 需要补的内容", ""]
        for it in bad:
            miss = it.get("missing") or []
            count = gap_of(it)
            lines.append(f"### {it['label']}（缺 {count} {it['unit']}）")
            lines.append("")
            lines.append(it.get("reason") or "")
            if it.get("hint"):
                lines.append("")
                lines.append(f"建议：{it['hint']}")
            if miss:
                lines.append("")
                lines.append("缺失清单（最多列 %d 条）：" % MISSING_KEEP)
                lines.append("")
                for m in miss:
                    lines.append(f"- `{m}`")
            lines.append("")

    skipped = [i for i in items if i["status"] == ST_SKIPPED]
    if skipped:
        lines += ["## 已主动跳过", "",
                  "以下项目是导出时用了跳过选项，不计入不完整：", ""]
        for it in skipped:
            lines.append(f"- {it['label']}：{it.get('reason') or ''}")
        lines.append("")

    unknown = [i for i in items if i["status"] == ST_UNKNOWN]
    if unknown:
        lines += ["## 无法判断", "",
                  "以下项目现在判不了，**不代表有问题**（逐条原因见下）：", ""]
        for it in unknown:
            lines.append(f"- {it['label']}：{it.get('reason') or ''}")
        lines.append("")

    lines += ["---", "",
              "本报告由 `Mirror_export --check-full` 生成，只做判定、不会自动补拉；",
              "补齐的方式是再导出一轮（增量导出会复用已有缓存，不会重下未变内容）。", ""]
    return "\n".join(lines)


def write_report(out: Path, report: dict) -> tuple:
    """把报告写到 `log/` 子目录，返回 (json 路径, md 路径)。

    落盘必须包在 `ex.cancel_blocked()` 里：与导出的收尾写盘同口径，避免
    「json 写了一半被中断」留下坏文件。

    目录选择的理由：报告**不能进 `data/`**（会牵动 `manifest.json`、
    `viewer/index.html` 的 script 顺序与 hub 统计口径），也不该散在包根
    （那里是查看器入口，用户拷包/对照目录时会被两个报告文件干扰）。
    `log/` 是纯粹的旁路目录，删掉对镜像包毫无影响。
    """
    out = Path(out)
    log_dir = out / REPORT_DIR
    jp = log_dir / REPORT_JSON
    mp = log_dir / REPORT_MD
    # 路径必须在序列化**之前**进报告：以前 run() 在 write_report() 之后才写这个键，
    # 于是落盘的 json 里永远没有它 —— 打开存档的人无从知道 md 在哪。
    report["report_paths"] = {"json": str(jp), "md": str(mp)}
    with ex.cancel_blocked("写出检查报告"):
        # 建目录也放进静默区：它同样会改磁盘，中断时不该留下半成品目录。
        log_dir.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        mp.write_text(render_markdown(report), encoding="utf-8")
    return jp, mp


# ---------------------------------------------------------------- 入口

def run(args) -> dict:
    """检查入口。返回报告 dict（CLI 与 GUI 共用）。

    阶段表在入口切换：`set_stage_table("check")` 顺带 reset_progress /
    等价地把「已见阶段」清空，所以同一进程里连续「检查 → 导出 → 检查」都正常。
    """
    ex.set_stage_table("check")
    ex.reset_cancel()

    out = Path(getattr(args, "out", "") or "")
    if not out.exists() or not (out / "data").is_dir():
        ex.log(f"[检查] 错误: 输出目录里没有 data/ 缓存，不是一个导出包: {out}")
        raise SystemExit(1)

    offline_only = bool(getattr(args, "check_offline", False))
    token = ""
    if not offline_only:
        token = (getattr(args, "token", None)
                 or ex.os.environ.get("GITHUB_TOKEN")
                 or ex.os.environ.get("GH_TOKEN") or "")
        if not token:
            ex.log("[检查] 错误: 联网检查需要 GITHUB_TOKEN（或改用 --check-offline 只查本地）")
            raise SystemExit(1)

    ex.stage_begin("读取本地包")
    facts = collect_local_facts(out)
    facts["offline_only"] = offline_only
    ex.log(f"[检查] 已读入 {out}")
    ex.log(f"[检查] 本地 {facts['counts']['commits']} commit / "
           f"{facts['counts']['prs']} PR / {facts['counts']['issues']} Issue / "
           f"{facts['counts']['tags']} Tag / {facts['counts']['branches']} 分支")
    ex.progress("读取本地包", 1, 1, "已读入")

    ex.stage_begin("离线判定")
    items = offline_items(facts)
    if offline_only:
        # 五项「只靠远端总数才能判定」的条目在离线时也要出现（P0-2）：
        # 缺席会让 summarize() 只看得到 8 条全绿的本地条目、总状态判成 complete。
        # 联网路径不在这里补 —— apply_remote_totals() 会按真实总数重建它们。
        items.update(_offline_remote_items(facts))
    ex.progress("离线判定", 1, 1, f"{len(items)} 项已判定")

    if offline_only:
        ex.log("[检查] 跳过远端比对（--check-offline）")
    else:
        repo = facts.get("repo") or getattr(args, "repo", "") or ""
        if not repo:
            ex.log("[检查] 错误: 包里没有记录仓库名（meta.repo），无法联网比对")
            raise SystemExit(1)

        ex.stage_begin("远端总数")
        totals = probe_remote_totals(repo, token)
        facts["remote_head"] = _remote_head(repo, token, facts.get("default_branch"))
        got = sum(1 for v in totals.values() if v is not None)
        ex.log(f"[检查] 远端总数：{got}/6 项取到")
        apply_remote_totals(items, totals, facts)
        ex.progress("远端总数", 1, 1, f"{got}/6")

        ex.stage_begin("提交缺口")
        diffs = {"commits": diff_commits(repo, token, facts.get("local_tip"),
                                         facts.get("remote_head") or facts.get("default_branch"))}
        ex.log(f"[检查] 提交缺口：{diffs['commits'].get('missing_count', 0)} 条")
        ex.progress("提交缺口", 1, 1, f"{diffs['commits'].get('missing_count', 0)} 条")

        ex.stage_begin("文件与图片")
        tree = fetch_tree_at(repo, token, facts.get("local_tip"))
        if tree is None:
            ex.log("  [warn] 检查: 拿不到远端文件树，文件与图片差异无法比对")
            diffs["tree"] = {}
        else:
            diffs["tree"] = diff_remote_tree(tree, facts)
        apply_diffs(items, facts, diffs)
        ex.progress("文件与图片", 1, 1, f"缺 {len(diffs.get('tree', {}).get('missing_paths', []))} 个文件")

    report = build_report(facts, items)
    ex.stage_begin("写出报告")
    jp, mp = write_report(out, report)   # 内部会把 report_paths 写进 report
    for line in render_text(report):
        ex.log(line)
    ex.log(f"[检查] 报告：{jp}")
    ex.log(f"[检查] 报告：{mp}")
    ex.progress("写出报告", 1, 1, mp.name)
    return report


def _remote_head(repo: str, token: str, branch: str | None) -> str | None:
    """远端默认分支的 HEAD sha。取不到返回 None（不猜）。"""
    try:
        info, _ = ex.http_get(f"{ex.API}/repos/{repo}", token)
        b = branch or info.get("default_branch") or "main"
        tree_ref, _ = ex.http_get(
            f"{ex.API}/repos/{repo}/git/ref/heads/{urllib.parse.quote(b)}", token)
        return ((tree_ref.get("object") or {}).get("sha")) or None
    except Exception as e:  # noqa: BLE001 - 取不到就只影响「基准」展示
        ex.log(f"  [warn] 检查: 取远端 HEAD 失败: {e}")
        return None
