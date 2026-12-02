#!/usr/bin/env python3
"""Mirror_export · 全量检查（镜像包完整性判定，issue #30）。

判定一个已经导出的镜像包「全不全」，**不重新拉一遍**。分两半：

- 离线半边：只读包内数据，查「包自己有没有破洞」——某条 PR 的 diff 没抓到、
  某条 commit 的父提交不在本地（历史断层）、某张图上写了却不在树里。不联网，
  也不会因为上游更新而变化。
- 联网半边：拿远端当前总数与本地条数比，判断是不是被 `--max-prs` 这类
  上限截断，并列出具体缺了哪几条。

三态模型（**核心纪律**：不许把「不知道」说成「不完整」）：

- ``complete``   远端总数拿到了，且本地不少；
- ``incomplete`` 有确凿证据：撞上限 / 成功标记缺失 / 差集非空 / 树被截断；
- ``unknown``    远端取不到，或旧包 meta 没有自述字段，判不了；
- ``skipped``    包是带 `--skip-details` 这类选项导出的，该项本来就不抓。

为什么必须有三态：现网的历史包都没有 `meta.options` / `limits.tags`，
二态判定会让新版一上线就把所有旧包标成「不完整」，用户从此不信这个按钮。

本模块**只做判定与报告**，不做补拉：缺失项的修复交给下一次导出（增量导出会
累积缓存）。AGENTS.md 明确禁止在第二处再写一份下载口径。
"""

from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path

import export as ex

# --- 判定结果的三态 + 一个「主动跳过」 ---
ST_COMPLETE = "complete"
ST_INCOMPLETE = "incomplete"
ST_UNKNOWN = "unknown"
ST_SKIPPED = "skipped"

# 报告里的固定条目（顺序即展示顺序）
ITEM_ORDER = [
    "commits", "prs", "issues", "tags", "releases", "branches",
    "pr_details", "issue_comments", "commit_diffs",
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
          fix_param: str = "", fix_value=None) -> dict:
    """构造一个报告条目。字段固定，GUI 与 md 渲染都按这份结构读。

    `fix_param` / `fix_value` 是**结构化的补拉建议**（例如 `max_prs=29`），
    给「两句话总结」直接拼用；`hint` 仍是给人看的自然语言句子。
    两者分开是因为总结要的是「把什么设置到多少」，而从一句中文里抠参数
    既不可靠也不可测。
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

    返回 (可达的真实提交条数, 断链 sha 列表, 是否已到达根提交)。
    """
    idx = commit_index(data)
    tip = local_main_tip(data)
    if not tip or tip not in idx:
        return 0, [], False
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
    return len(seen) - len(gaps), gaps, reached_root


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
        "assets_skipped": bool(options.get("no_assets")),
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
    """
    options = facts["options"]
    data = facts["data"]
    limits = facts["limits"]
    items = {}

    # -- 详情空洞：成功标记缺失就是确凿的空洞 --
    skip_details = bool(options.get("skip_details"))

    prs = data.get("prs") or []
    if skip_details:
        items["pr_details"] = _item("pr_details", local=len(prs), status=ST_SKIPPED,
                                    reason="导出时用了 --skip-details，本轮本就不抓 PR diff")
    else:
        # 旧包的 PR 可能没有 files_fetched 字段（该标记是后加的）：老接口下
        # 「有非空 files」同样算抓到了，与导出侧的复用判据保持同一口径
        holes = [p.get("number") for p in prs if isinstance(p, dict)
                 and not p.get("files_fetched") and not p.get("files")]
        items["pr_details"] = _item(
            "pr_details", local=len(prs) - len(holes), remote=None,
            status=ST_INCOMPLETE if holes else ST_COMPLETE,
            reason=(f"{len(holes)} 个 PR 的 diff 没抓到（files_fetched=false），"
                    "再导出一轮会补" if holes else "全部 PR 的 diff 都抓到了"),
            missing=[str(n) for n in holes],
        )

    issues = data.get("issues") or []
    if skip_details:
        items["issue_comments"] = _item("issue_comments", local=len(issues), status=ST_SKIPPED,
                                        reason="导出时用了 --skip-details，本轮本就不抓评论")
    else:
        iholes = [i.get("number") for i in issues if isinstance(i, dict)
                  and not i.get("comments_fetched") and not i.get("issue_comments")]
        items["issue_comments"] = _item(
            "issue_comments", local=len(issues) - len(iholes),
            status=ST_INCOMPLETE if iholes else ST_COMPLETE,
            reason=(f"{len(iholes)} 个 Issue 的评论没抓到（comments_fetched=false）"
                    if iholes else "全部 Issue 的评论都已确认"),
            missing=[str(n) for n in iholes],
        )

    commits = data.get("commits") or []
    if skip_details:
        items["commit_diffs"] = _item("commit_diffs", local=len(commits), status=ST_SKIPPED,
                                      reason="导出时用了 --skip-details，本轮本就不抓 commit diff")
    else:
        # has_diff / files 任一为真即「抓到过」；两者皆空说明上轮失败或超预算
        choles = [c.get("sha") for c in commits if isinstance(c, dict)
                  and not c.get("has_diff") and not c.get("files")]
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
    f = facts["files"]
    if f["tree_truncated"]:
        items["files"] = _item("files", local=f["tree_blobs"], status=ST_INCOMPLETE,
                               reason="文件树被 GitHub 截断（tree.truncated=true），大仓需改用分目录拉取")
    elif f["text_skipped"]:
        items["files"] = _item("files", local=f["tree_blobs"], status=ST_SKIPPED,
                               reason="导出时用了 --no-contents，只保留文件树")
    elif f["missing_text"]:
        items["files"] = _item("files", local=f["contents"], remote=f["expect_text"],
                               status=ST_INCOMPLETE,
                               reason=f"应当缓存 {f['expect_text']} 个文本，实际只有 {f['contents']} 个",
                               missing=f["missing_text"])
    else:
        items["files"] = _item("files", local=f["contents"], remote=f["expect_text"],
                               status=ST_COMPLETE,
                               reason=f"文本 {f['contents']} / 应有 {f['expect_text']}，树 {f['tree_blobs']} 项")

    # -- 图片 --
    im = facts["images"]
    if im["assets_skipped"]:
        items["images"] = _item("images", local=0, status=ST_SKIPPED,
                               reason="导出时用了 --no-assets，图片本就没下载")
        items["body_images"] = _item("body_images", local=0, status=ST_SKIPPED,
                                     reason="导出时用了 --no-assets")
    else:
        items["images"] = _item(
            "images", local=im["repo_images"] - len(im["missing_repo"]), remote=im["repo_images"],
            status=ST_INCOMPLETE if im["missing_repo"] else ST_COMPLETE,
            reason=(f"{len(im['missing_repo'])} 张仓库图片缺失或与索引 sha 不符"
                    if im["missing_repo"] else f"仓库图片 {im['repo_images']} 张全部就位"),
            missing=im["missing_repo"],
        )
        items["body_images"] = _item(
            "body_images", local=im["body_images"] - len(im["missing_body"]), remote=im["body_images"],
            status=ST_INCOMPLETE if im["missing_body"] else ST_COMPLETE,
            reason=(f"{len(im['missing_body'])} 张正文外链图缺失（meta.image_map 指向的文件不存在）"
                    if im["missing_body"] else f"正文外链图 {im['body_images']} 张全部就位"),
            missing=im["missing_body"],
        )

    # -- 历史断链：纯离线，永远不会因远端前进而变红 --
    reached, gaps, at_root = facts["history"]
    if not facts["local_tip"]:
        items["commits"] = _item("commits", local=facts["counts"]["commits"], status=ST_UNKNOWN,
                                 reason="包里没有可定位的主干 tip，无法判断历史是否完整")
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

    for key in ("prs", "issues", "tags", "releases", "branches"):
        local = facts["counts"].get(key, 0)
        remote = totals.get(key)
        current = items.get(key)

        if key == "branches" and options.get("no_branches"):
            items[key] = _item(key, local=local, remote=remote, status=ST_SKIPPED,
                               reason="导出时用了 --no-branches，分支数据本就没导")
            continue
        if current is not None and current["status"] == ST_INCOMPLETE:
            # 已经有了更硬的证据（目前只可能是别的规则判的），补上远端数就够
            current["remote"] = remote
            continue

        if remote is None:
            items[key] = _item(
                key, local=local, remote=None, status=ST_UNKNOWN,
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
            items[key] = _item(
                key, local=local, remote=remote, status=ST_INCOMPLETE,
                reason=f"本地 {local} / 远端 {remote}，少 {gap}（当前上限没撞到，可能是多轮之间新增的）",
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
    elif remote_c is None:
        items["commits"] = _item(
            "commits", local=local_c, remote=None, status=ST_UNKNOWN,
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

    返回 {missing, missing_count, truncated, ahead_by, status}；
    出错时 `error` 字段带上原因，调用方据此把该项记成 unknown。
    """
    if not base_sha or not head_ref:
        return {"missing": [], "missing_count": 0, "truncated": False, "error": "缺少比对基准"}
    if base_sha == head_ref:
        return {"missing": [], "missing_count": 0, "truncated": False, "ahead_by": 0,
                "status": "identical"}
    collected: list = []
    total = None
    ahead = None
    state = None
    truncated = False
    for page in range(1, COMPARE_MAX_PAGES + 1):
        url = (f"{ex.API}/repos/{repo}/compare/"
               f"{urllib.parse.quote(base_sha)}...{urllib.parse.quote(head_ref)}"
               f"?per_page={COMPARE_PER_PAGE}&page={page}")
        try:
            raw, _ = ex.http_get(url, token)
        except Exception as e:  # noqa: BLE001 - 单项失败不影响其它条目
            return {"missing": collected, "missing_count": total if total is not None else len(collected),
                    "truncated": True, "error": str(e)}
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
    # 去重（compare 分页偶尔在边界上重复一条）
    seen: set = set()
    missing = []
    for sha in collected:
        if sha and sha not in seen:
            seen.add(sha)
            missing.append(sha)
    declared = total if isinstance(total, int) else len(missing)
    if len(missing) < declared:
        truncated = True
    return {
        "missing": missing,
        "missing_count": declared,
        "truncated": truncated,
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
                reason=f"远端比对失败，无法确认是否落后：{commit_diff['error']}",
            )
    elif commit_diff.get("missing"):
        missing = commit_diff["missing"]
        total = commit_diff.get("missing_count") or len(missing)
        reason = f"远端比本地多 {total} 条提交"
        if commit_diff.get("truncated"):
            reason += "（只列出前 %d 条）" % min(len(missing), MISSING_KEEP)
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
        if tree_diff.get("missing_paths"):
            items["files"] = _item(
                "files", local=(cur_files or {}).get("local"),
                remote=(cur_files or {}).get("remote"),
                status=ST_INCOMPLETE,
                reason=f"远端有 {len(tree_diff['missing_paths'])} 个文件本地没有"
                       f"（远端树共 {tree_diff['remote_blobs']} 个文件）",
                missing=tree_diff["missing_paths"],
                hint="再导出一轮即可补齐；文件内容按 blob sha 增量，不会重下未变的文件",
            )
        elif cur_files is not None and cur_files["status"] != ST_INCOMPLETE:
            # 本地覆盖了远端全部文件：把「远端有而本地没有 = 0」写清楚。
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
        if miss_img:
            items["images"] = _item(
                "images", local=(cur_img or {}).get("local"),
                remote=(cur_img or {}).get("remote"),
                status=ST_INCOMPLETE,
                reason=f"远端树里有 {len(miss_img)} 张图片本地没有"
                       f"（远端树共 {tree_diff['remote_blobs']} 个 blob）",
                missing=miss_img,
                hint="再导出一轮即可；图片按 blob sha 增量，未变的不重下",
            )
    return items


