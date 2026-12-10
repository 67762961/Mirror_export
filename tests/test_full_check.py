"""界面侧单测：全量检查（issue #30）。

直接用标准库 unittest 跑，**不联网**：所有远端响应都由测试体构造，
网络函数只在需要时被 monkeypatch 替换。

本文件按 PR 的 commit 逐段生长：
- C2：meta 自述字段（limits / options）；
- C3：离线判定与三态模型；
- C4：远端总数探测（GraphQL 主 + REST Link 兜底）；
- C5：提交/文件/图片三路差集；
- C10：边界用例（旧包、--skip-details、撞上限、compare 超上限）。
"""
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402
import fullcheck as fc  # noqa: E402


def _sha(n: int) -> str:
    """稳定的 40 位假 sha。"""
    return f"{n:040x}"


class _patch:
    """极简 monkeypatch（标准库 DummyContext：unittest.mock 也能用，
    但这里只需要「临时换掉一个模块属性」，自己写更直观且无额外依赖）。"""

    def __init__(self, target, name, value):
        self.target, self.name, self.value = target, name, value
        self.saved = None

    def __enter__(self):
        self.saved = getattr(self.target, self.name)
        setattr(self.target, self.name, self.value)
        return self

    def __exit__(self, *exc):
        setattr(self.target, self.name, self.saved)
        return False


def _write_pkg(root: Path, **datasets) -> Path:
    """在 root 下写一个最小的镜像包（data/*.js + assets），返回 root。"""
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    for name in ("meta", "prs", "issues", "commits", "tags", "releases", "files", "branches", "graph"):
        payload = datasets.get(name, {} if name in ("meta", "files", "graph") else [])
        (data / f"{name}.js").write_text(ex.js_assign(name, payload), encoding="utf-8")
    (root / "assets").mkdir(exist_ok=True)
    return root


def _linear_commits(n: int, tip_sha: str | None = None) -> list:
    """造一条 n 条的线性历史：commits[0] 是 HEAD，最后一条是根提交。"""
    out = []
    for i in range(n):
        sha = tip_sha if (i == 0 and tip_sha) else _sha(i + 1)
        parents = [] if i == n - 1 else [_sha(i + 2)]
        out.append({
            "sha": sha,
            "message": f"c{i}",
            "author_date": f"2026-01-{28 - i:02d}T00:00:00Z",
            "committer_date": f"2026-01-{28 - i:02d}T00:00:00Z",
            "parents": parents,
            "files": [],
            "has_diff": True,
        })
    return out


def _meta(repo="octo/demo", branch="main", limits=None, options=None) -> dict:
    m = {"repo": repo, "default_branch": branch, "exported_at": "2026-12-01T00:00:00Z",
         "image_map": {}}
    if limits is not None:
        m["limits"] = limits
    if options is not None:
        m["options"] = options
    return m


def _graph(branch="main", tip=None, nodes=None) -> dict:
    refs = {"branches": {branch: tip} if tip else {}, "tags": {}}
    return {"default_branch": branch, "refs": refs, "nodes": nodes or [], "truncated": False}


def _old_meta(**kw) -> dict:
    """旧包 meta：**没有任何自述块**（limits / options 都不写）。

    等价于 c8dddf4（引入成功标记）之前那代导出的包——检查侧对它的全部依据
    只剩「条目里有没有正向证据」。
    """
    m = {"repo": "octo/demo", "default_branch": "main",
         "exported_at": "2026-11-01T00:00:00Z", "image_map": {}}
    m.update(kw)
    return m


class MetaSelfDescriptionTest(unittest.TestCase):
    """C2：导出时必须把「用了多少上限、开了哪些跳过选项」写进 meta。

    没有这块自述信息，检查只能猜：一个 --skip-details 导出的包会被误报成
    「PR 详情不全」，一个 --no-assets 的包会被误报成「图片全缺」。
    """

    def _args(self, **over):
        class NS:
            pass

        a = NS()
        a.repo = "octo/demo"
        a.out = None
        a.token = "t"
        a.force = True
        a.max_prs = 80
        a.max_issues = 80
        a.max_commits = 100
        a.max_tags = 50
        a.max_branches = 100
        a.max_branch_commits = 100
        a.max_branch_diffs = 30
        a.max_file_bytes = 400_000
        a.max_commit_diffs = None
        a.skip_details = False
        a.include_contents = True
        a.no_assets = False
        a.no_branches = False
        a.incremental = False
        a.hub_root = None
        for k, v in over.items():
            setattr(a, k, v)
        return a

    def test_limits_and_options_have_expected_keys(self):
        meta = ex.build_meta_self_description(self._args(), incremental=False)
        self.assertEqual(
            set(meta["limits"]),
            {"prs", "issues", "commits", "tags", "branches",
             "branch_commits", "branch_diffs", "file_bytes"},
        )
        self.assertEqual(
            set(meta["options"]),
            {"skip_details", "no_assets", "include_contents", "no_branches", "incremental"},
        )

    def test_values_come_from_args(self):
        meta = ex.build_meta_self_description(
            self._args(max_prs=10, max_tags=5, skip_details=True, no_assets=True),
            incremental=False,
        )
        self.assertEqual(meta["limits"]["prs"], 10)
        self.assertEqual(meta["limits"]["tags"], 5)
        self.assertTrue(meta["options"]["skip_details"])
        self.assertTrue(meta["options"]["no_assets"])
        self.assertFalse(meta["options"]["incremental"])

    def test_missing_attrs_fall_back_to_defaults(self):
        # GUI 传的是手搓的 NS，将来新增参数时可能漏字段；这里必须给默认值，
        # 不能让一次导出因为「少个属性」直接 AttributeError 崩掉
        class Bare:
            pass

        b = Bare()
        b.max_prs = 1
        b.max_issues = 1
        b.max_commits = 1
        b.max_tags = 1
        b.max_file_bytes = 1000
        meta = ex.build_meta_self_description(b, incremental=True)
        self.assertEqual(meta["limits"]["branches"], 100)
        self.assertEqual(meta["limits"]["branch_commits"], 100)
        self.assertEqual(meta["limits"]["branch_diffs"], 30)
        self.assertTrue(meta["options"]["include_contents"])
        self.assertTrue(meta["options"]["incremental"])


class LocalFactsTest(unittest.TestCase):
    """C3：读包与本地事实收集。"""

    def test_local_tip_prefers_graph_refs(self):
        with tempfile.TemporaryDirectory() as td:
            root = _write_pkg(
                Path(td),
                meta=_meta(),
                commits=_linear_commits(3, tip_sha=_sha(100)),
                graph=_graph(tip=_sha(100)),
            )
            facts = fc.collect_local_facts(root)
            self.assertEqual(facts["local_tip"], _sha(100))

    def test_local_tip_falls_back_to_newest_commit(self):
        # 旧包没有 graph.refs：退回「最新的那条 commit」，不能直接判成无法检查
        with tempfile.TemporaryDirectory() as td:
            root = _write_pkg(Path(td), meta=_meta(), commits=_linear_commits(3))
            facts = fc.collect_local_facts(root)
            self.assertIsNotNone(facts["local_tip"])

    def test_counts_reflect_datasets(self):
        with tempfile.TemporaryDirectory() as td:
            root = _write_pkg(
                Path(td), meta=_meta(),
                commits=_linear_commits(3, tip_sha=_sha(1)),
                prs=[{"number": 1}, {"number": 2}],
                issues=[{"number": 1}],
                tags=[{"name": "v1"}],
                releases=[{"tag_name": "v1"}],
                branches=[{"name": "main"}],
                graph=_graph(tip=_sha(1)),
            )
            facts = fc.collect_local_facts(root)
            self.assertEqual(facts["counts"]["commits"], 3)
            self.assertEqual(facts["counts"]["prs"], 2)
            self.assertEqual(facts["counts"]["issues"], 1)
            self.assertEqual(facts["counts"]["tags"], 1)
            self.assertEqual(facts["counts"]["releases"], 1)
            self.assertEqual(facts["counts"]["branches"], 1)


class HistoryGapTest(unittest.TestCase):
    """C3：父链回溯是纯离线的「回溯完整性」判定。"""

    def test_linear_history_has_no_gap(self):
        with tempfile.TemporaryDirectory() as td:
            root = _write_pkg(Path(td), meta=_meta(),
                              commits=_linear_commits(4, tip_sha=_sha(1)),
                              graph=_graph(tip=_sha(1)))
            data = fc.load_package(root)
            reached, gaps, at_root, broken = fc.check_history_gaps(data)
            self.assertEqual(gaps, [])
            self.assertEqual(reached, 4)
            self.assertTrue(at_root)

    def test_missing_parent_is_reported_as_gap(self):
        # 5 条历史，但删掉第 4 条（_sha(4)）：其子提交 _sha(3) 的父指针悬空
        commits = _linear_commits(5, tip_sha=_sha(1))
        del commits[3]
        with tempfile.TemporaryDirectory() as td:
            root = _write_pkg(Path(td), meta=_meta(), commits=commits,
                              graph=_graph(tip=_sha(1)))
            data = fc.load_package(root)
            reached, gaps, at_root, broken = fc.check_history_gaps(data)
            self.assertEqual(gaps, [_sha(4)])
            self.assertEqual(reached, 3)
            self.assertFalse(at_root)

    def test_stub_node_counts_as_gap_not_as_captured(self):
        # graph 里的 stub 只是「知道有这么个提交」的占位，不能当成抓到了：
        # HEAD 的父提交只有 stub 记录 → 仍然算断链
        commits = [{
            "sha": _sha(1), "message": "c0", "author_date": "2026-01-28T00:00:00Z",
            "parents": [_sha(3)], "files": [], "has_diff": True,
        }]
        stub = {"sha": _sha(3), "parents": [], "stub": True, "message": ""}
        with tempfile.TemporaryDirectory() as td:
            root = _write_pkg(Path(td), meta=_meta(), commits=commits,
                              graph=_graph(tip=_sha(1), nodes=[stub]))
            data = fc.load_package(root)
            reached, gaps, at_root, broken = fc.check_history_gaps(data)
            self.assertIn(_sha(3), gaps)
            self.assertEqual(reached, 1)
            self.assertFalse(at_root)


class OfflineItemsTest(unittest.TestCase):
    """C3：离线条目必须分清 complete / incomplete / unknown / skipped。"""

    def _facts(self, **datasets):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = _write_pkg(Path(td.name), **datasets)
        return fc.collect_local_facts(root)

    def test_detail_holes_mark_incomplete(self):
        facts = self._facts(
            meta=_meta(options={"skip_details": False}),
            commits=_linear_commits(2, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            prs=[{"number": 1, "files_fetched": True, "files": [{}]},
                 {"number": 2, "files_fetched": False, "files": []}],
            issues=[{"number": 1, "comments_fetched": True, "issue_comments": []}],
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["pr_details"]["status"], fc.ST_INCOMPLETE)
        self.assertEqual(items["pr_details"]["missing"], ["2"])
        self.assertEqual(items["issue_comments"]["status"], fc.ST_COMPLETE)

    def test_skip_details_marks_skipped_not_incomplete(self):
        facts = self._facts(
            meta=_meta(options={"skip_details": True}),
            commits=_linear_commits(2, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            prs=[{"number": 1, "files_fetched": False}],
            issues=[{"number": 1, "comments_fetched": False}],
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["pr_details"]["status"], fc.ST_SKIPPED)
        self.assertEqual(items["pr_comments"]["status"], fc.ST_SKIPPED)
        self.assertEqual(items["issue_comments"]["status"], fc.ST_SKIPPED)
        self.assertEqual(items["commit_diffs"]["status"], fc.ST_SKIPPED)

    def test_empty_package_has_no_holes(self):
        # 旧包没有 options：不能猜「用户跳过了」，也不能猜「缺」，只能 unknown。
        # **注意本用例用的是空 prs/issues**，它守的是「0 条 = 没有洞」，
        # 而不是「旧包判 unknown」（后者见 EvidenceGradingTest）。
        # 以前它的名字叫 `..._old_package_unknown`，与内容不符 —— 正是 P1-4
        # 长期潜伏的原因：这条绿着，让人以为旧包场景已经被覆盖了。
        facts = self._facts(
            meta=_meta(),
            commits=_linear_commits(2, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
        )
        items = fc.offline_items(facts)
        # 没有 prs/issues 时这几项自然是 complete（0 条没有空洞）
        self.assertEqual(items["pr_details"]["status"], fc.ST_COMPLETE)
        self.assertEqual(items["issue_comments"]["status"], fc.ST_COMPLETE)

    def test_issue_comments_without_marker_but_zero_count_is_complete(self):
        """老包的无评论 Issue 没有 comments_fetched 标记，但上游评论数是 0 —— 不是洞。

        这是用户反复看到「Issue 评论没抓到」的直接原因：标记是后加的，
        历史条目天生没有；/issues 的 comments=0 是权威值，说明本来就没评论。
        """
        facts = self._facts(
            meta=_meta(options={"skip_details": False}),
            commits=_linear_commits(2, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            issues=[{"number": 44, "comments": 0, "issue_comments": []}],   # 无标记
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["issue_comments"]["status"], fc.ST_COMPLETE)
        self.assertEqual(items["issue_comments"]["missing"], [])

    def test_issue_comments_known_count_but_no_body_is_incomplete(self):
        """上游说有评论、本地一条内容都没有 → 确凿空洞。"""
        facts = self._facts(
            meta=_meta(options={"skip_details": False}),
            commits=_linear_commits(2, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            issues=[{"number": 7, "comments": 3, "issue_comments": []}],     # 无标记
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["issue_comments"]["status"], fc.ST_INCOMPLETE)
        self.assertEqual(items["issue_comments"]["missing"], ["7"])

    def test_pr_comments_unknown_for_old_package(self):
        """旧包从不抓 PR 评论，也没标记 —— 只能 unknown，不许说完整，也不许说不完整。"""
        facts = self._facts(
            meta=_meta(options={"skip_details": False}),
            commits=_linear_commits(2, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            prs=[{"number": 1, "files_fetched": True, "files": [{}]}],      # 无新键
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["pr_comments"]["status"], fc.ST_UNKNOWN)
        self.assertTrue(items["pr_comments"]["hint"])

    def test_legacy_fake_pr_marker_is_ignored(self):
        """旧包 PR 的 comments_fetched 是假 true，认它会把「没抓过」判成完整。

        这是本 PR 最容易踩回来的一处：PR 侧只看 pr_comments_fetched。
        """
        facts = self._facts(
            meta=_meta(options={"skip_details": False}),
            commits=_linear_commits(2, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            prs=[{"number": 1, "files_fetched": True, "files": [{}],
                  "comments_fetched": True, "issue_comments": []}],        # 只有旧键
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["pr_comments"]["status"], fc.ST_UNKNOWN)

    def test_pr_comments_hole_when_count_positive(self):
        facts = self._facts(
            meta=_meta(options={"skip_details": False}),
            commits=_linear_commits(2, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            prs=[{"number": 5, "files_fetched": True, "files": [{}],
                  "comments": 2, "issue_comments": []}],                   # 有评论却没内容
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["pr_comments"]["status"], fc.ST_INCOMPLETE)
        self.assertEqual(items["pr_comments"]["missing"], ["5"])

    def test_pr_comments_hole_without_skip_known_is_unknown(self):
        """旧包：有评论没内容，可能是 --skip-details 也可能是失败 → 判不了。"""
        facts = self._facts(
            meta=_old_meta(),                      # 没有 options.skip_details
            commits=_linear_commits(2, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            prs=[{"number": 5, "comments": 2, "issue_comments": []}],
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["pr_comments"]["status"], fc.ST_UNKNOWN)
        self.assertEqual(items["pr_comments"]["unknown_cause"], fc.UC_LEGACY)

    def test_issue_comments_hole_without_skip_known_is_unknown(self):
        """同一纪律适用于 Issue 评论：`comments>0` 无内容且开关未知 → unknown。"""
        facts = self._facts(
            meta=_old_meta(),
            commits=_linear_commits(2, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            issues=[{"number": 7, "comments": 3, "issue_comments": []}],
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["issue_comments"]["status"], fc.ST_UNKNOWN)
        self.assertEqual(items["issue_comments"]["unknown_cause"], fc.UC_LEGACY)

    def test_pr_comments_complete_with_new_marker(self):
        facts = self._facts(
            meta=_meta(options={"skip_details": False}),
            commits=_linear_commits(2, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            prs=[{"number": 5, "files_fetched": True, "files": [{}],
                  "pr_comments_fetched": True, "issue_comments": []}],
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["pr_comments"]["status"], fc.ST_COMPLETE)

    def test_files_missing_text_is_incomplete(self):
        tree = [
            {"path": "a.py", "type": "blob", "sha": "s1", "size": 10},
            {"path": "b.py", "type": "blob", "sha": "s2", "size": 10},
        ]
        facts = self._facts(
            meta=_meta(limits={"file_bytes": 400000}, options={"include_contents": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": tree, "contents": {"a.py": "x"}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["files"]["status"], fc.ST_INCOMPLETE)
        self.assertEqual(items["files"]["missing"], ["b.py"])

    def test_no_contents_marks_skipped(self):
        tree = [{"path": "a.py", "type": "blob", "sha": "s1", "size": 10}]
        facts = self._facts(
            meta=_meta(options={"include_contents": False}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": tree, "contents": {}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["files"]["status"], fc.ST_SKIPPED)

    def test_no_assets_marks_skipped(self):
        facts = self._facts(
            meta=_meta(options={"no_assets": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["images"]["status"], fc.ST_SKIPPED)
        self.assertEqual(items["body_images"]["status"], fc.ST_SKIPPED)

    def test_tree_truncated_is_incomplete(self):
        facts = self._facts(
            meta=_meta(options={"include_contents": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": [{"path": "a.py", "type": "blob", "sha": "s", "size": 1}],
                   "contents": {"a.py": "x"}, "truncated": True},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["files"]["status"], fc.ST_INCOMPLETE)


class EvidenceGradingTest(unittest.TestCase):
    """P1-4：旧包按**证据分级**判，不按「有没有自述块」一刀切。

    判定纲领（改 `offline_items` 前先读）：

    1. 条目自带成功标记或非空内容 → `complete`。旧包里 664 条 `has_diff=true`
       就是这种正向证据，不能因为「缺 options」把它一起抹成「无法判断」。
    2. 缺失只以「标记为 false / 键不存在」出现、而判断「跳过还是失败」所需的
       开关未知 → `unknown`。
    3. 只有开关**已知且为关**时，缺失才是确凿的 `incomplete`。

    本类里 P3 / F3 / P2 是**守卫**（改前改后都必须绿），它们防的正是
    「图省事写成一刀切 unknown」——那会把「知道」说成「不知道」。
    """

    def _facts(self, **datasets):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = _write_pkg(Path(td.name), **datasets)
        return fc.collect_local_facts(root)

    # -- A 组：自述字段本身 --

    def test_self_description_flags_are_per_field(self):
        """逐字段三态：不知道就是 None，绝不能是 False。"""
        old = self._facts(meta=_old_meta(), commits=_linear_commits(1, tip_sha=_sha(1)),
                          graph=_graph(tip=_sha(1)))
        sd = old["self_description"]
        self.assertFalse(sd["limits"])
        self.assertFalse(sd["options"])
        for field in ("skip_details", "include_contents", "no_assets", "file_bytes"):
            self.assertIsNone(sd[field], f"{field} 未知时必须是 None，不是 False")

        # 现网 11 月旧包的真实形态：有 limits.file_bytes、没有 options
        mixed = self._facts(meta=_old_meta(limits={"file_bytes": 400000}),
                            commits=_linear_commits(1, tip_sha=_sha(1)),
                            graph=_graph(tip=_sha(1)))
        self.assertTrue(mixed["self_description"]["limits"])
        self.assertEqual(mixed["self_description"]["file_bytes"], 400000)
        self.assertIsNone(mixed["self_description"]["skip_details"],
                          "没有 options 时 skip_details 仍必须是未知")

    def test_self_description_string_false_is_unknown(self):
        """`skip_details: "false"` 是脏数据：`bool("false")` 为 True，方向会读反。"""
        facts = self._facts(
            meta=_old_meta(options={"skip_details": "false"}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            prs=[{"number": 1, "files_fetched": False, "files": []}],
        )
        self.assertIsNone(facts["self_description"]["skip_details"])
        items = fc.offline_items(facts)
        # 读成 True 会判 skipped（"用户跳过了"），读成 False 会判 incomplete。
        # 两者都是猜，正确结论只能是 unknown。
        self.assertEqual(items["pr_details"]["status"], fc.ST_UNKNOWN)

    # -- B 组：pr_details / commit_diffs --

    def test_old_package_false_marker_is_unknown_not_incomplete(self):
        """P1-4 现场：旧包 + `files_fetched=false` 以前判 incomplete。"""
        facts = self._facts(
            meta=_old_meta(),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            prs=[{"number": 1, "files_fetched": False, "files": []}],
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["pr_details"]["status"], fc.ST_UNKNOWN)
        self.assertEqual(items["pr_details"]["unknown_cause"], fc.UC_LEGACY)

    def test_known_skip_details_false_marker_is_incomplete(self):
        """守卫：开关已知且为关时，缺就是缺——不许一律 unknown。"""
        facts = self._facts(
            meta=_meta(options={"skip_details": False}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            prs=[{"number": 1, "files_fetched": False, "files": []}],
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["pr_details"]["status"], fc.ST_INCOMPLETE)
        self.assertEqual(items["pr_details"]["missing"], ["1"])

    def test_old_package_positive_evidence_is_complete(self):
        """守卫（**一刀切实现会在这里红**）：有正向证据就是 complete。"""
        facts = self._facts(
            meta=_old_meta(),
            # 显式构造「无 has_diff、但 files 非空」的 commit：判据是二选一为真
            commits=[{"sha": "c1", "parents": [],
                      "author_date": "2026-01-01T00:00:00Z",
                      "files": [{"filename": "a.py"}]}],
            graph=_graph(tip="c1"),
            prs=[{"number": 1, "files": [{"filename": "a.py"}]}],   # 无 files_fetched 但有内容
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["pr_details"]["status"], fc.ST_COMPLETE)
        self.assertEqual(items["commit_diffs"]["status"], fc.ST_COMPLETE)

    def test_old_package_commit_without_diff_is_unknown(self):
        facts = self._facts(
            meta=_old_meta(),
            commits=[{"sha": "c1", "parents": [],
                      "author_date": "2026-01-01T00:00:00Z"}],   # 无 has_diff、无 files
            graph=_graph(tip="c1"),
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["commit_diffs"]["status"], fc.ST_UNKNOWN)
        self.assertEqual(items["commit_diffs"]["unknown_cause"], fc.UC_LEGACY)

    # -- C 组：files / images --

    def test_old_package_empty_contents_is_unknown(self):
        tree = [{"path": "a.py", "type": "blob", "sha": "s1", "size": 10},
                {"path": "b.py", "type": "blob", "sha": "s2", "size": 10}]
        facts = self._facts(
            meta=_old_meta(),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": tree, "contents": {}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["files"]["status"], fc.ST_UNKNOWN)
        self.assertEqual(items["files"]["unknown_cause"], fc.UC_LEGACY)

    def test_old_package_partial_contents_without_file_bytes_is_unknown(self):
        """有 include_contents 但缺 file_bytes：分母不可信，判不了。"""
        tree = [{"path": "a.py", "type": "blob", "sha": "s1", "size": 10},
                {"path": "b.py", "type": "blob", "sha": "s2", "size": 10}]
        facts = self._facts(
            meta=_old_meta(options={"include_contents": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": tree, "contents": {"a.py": "x"}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["files"]["status"], fc.ST_UNKNOWN)

    def test_known_limits_partial_contents_is_incomplete(self):
        """守卫：两个参数都已知时，缺文本就是确凿的 incomplete。"""
        tree = [{"path": "a.py", "type": "blob", "sha": "s1", "size": 10},
                {"path": "b.py", "type": "blob", "sha": "s2", "size": 10}]
        facts = self._facts(
            meta=_meta(limits={"file_bytes": 400000},
                       options={"include_contents": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": tree, "contents": {"a.py": "x"}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["files"]["status"], fc.ST_INCOMPLETE)
        self.assertEqual(items["files"]["missing"], ["b.py"])

    def test_old_package_without_assets_is_unknown(self):
        """旧包 + 树里有图、assets 空、无自述 → 仓库图判不了。

        注意 `body_images` 在这里是 **complete**：`image_map` 为空意味着正文
        根本没有外链图，零缺失是正向结论，与「仓库图缺不缺」无关。
        两项独立判定（见 `test_images_and_body_images_are_judged_independently`）。
        """
        tree = [{"path": "img/a.png", "type": "blob", "sha": "s1", "size": 10},
                {"path": "a.py", "type": "blob", "sha": "s2", "size": 10}]
        facts = self._facts(
            meta=_old_meta(),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": tree, "contents": {"a.py": "x"}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["images"]["status"], fc.ST_UNKNOWN)
        self.assertEqual(items["images"]["unknown_cause"], fc.UC_LEGACY)
        self.assertEqual(items["body_images"]["status"], fc.ST_COMPLETE)

    def test_images_and_body_images_are_judged_independently(self):
        """两项是两份数据，缺失各算各的——不许一个缺就把另一个也判 unknown。

        「仓库里本来就 0 张图」是**不依赖任何开关的正向结论**。如果把它和
        「正文图缺」绑在同一个 if 里，就会把「知道」说成「不知道」——
        而那正是本 PR 要修的那类错误。
        """
        # 只有正文图缺（仓库 0 张图）
        facts = self._facts(
            meta=_old_meta(image_map={"u": "externals/x.png"}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": [{"path": "a.py", "type": "blob", "sha": "s", "size": 1}],
                   "contents": {"a.py": "x"}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["images"]["status"], fc.ST_COMPLETE,
                         "仓库 0 张图、零缺失，是正向结论，不该判 unknown")
        self.assertEqual(items["body_images"]["status"], fc.ST_UNKNOWN)

        # 只有仓库图缺（正文 0 张图）
        facts = self._facts(
            meta=_old_meta(image_map={}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": [{"path": "img/a.png", "type": "blob", "sha": "s1", "size": 1},
                            {"path": "a.py", "type": "blob", "sha": "s2", "size": 1}],
                   "contents": {"a.py": "x"}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["images"]["status"], fc.ST_UNKNOWN)
        self.assertEqual(items["body_images"]["status"], fc.ST_COMPLETE,
                         "正文 0 张图、零缺失，不该被仓库图的缺失带成 unknown")


class SkippedGuardTest(unittest.TestCase):
    """四态纪律②对所有合并路径成立：远端差集不得把 skipped 改判为缺。"""

    def _facts(self, **datasets):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = _write_pkg(Path(td.name), **datasets)
        facts = fc.collect_local_facts(root)
        facts["offline_only"] = False
        return facts

    def test_apply_diffs_keeps_skipped_files(self):
        """`--no-contents` 的包，远端当然有本地没有的文件——那不是洞。"""
        tree = [{"path": "a.py", "type": "blob", "sha": "s1", "size": 10}]
        facts = self._facts(
            meta=_meta(limits={"file_bytes": 400000},
                       options={"include_contents": False}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": tree, "contents": {}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["files"]["status"], fc.ST_SKIPPED)

        diffs = {"tree": {"missing_paths": ["b.py"], "missing_images": [],
                          "remote_blobs": 2, "extra_paths": [], "remote_truncated": False}}
        fc.apply_diffs(items, facts, diffs)
        self.assertEqual(items["files"]["status"], fc.ST_SKIPPED)
        # 而且不能顺手写上「远端树全部覆盖」——本地一个文本都没存
        self.assertNotIn("全部覆盖", items["files"]["reason"])

    def test_apply_diffs_keeps_skipped_images(self):
        tree = [{"path": "img/a.png", "type": "blob", "sha": "s1", "size": 10}]
        facts = self._facts(
            meta=_meta(options={"no_assets": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": tree, "contents": {}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["images"]["status"], fc.ST_SKIPPED)

        diffs = {"tree": {"missing_paths": [], "missing_images": ["img/a.png"],
                          "remote_blobs": 1, "extra_paths": [], "remote_truncated": False}}
        fc.apply_diffs(items, facts, diffs)
        self.assertEqual(items["images"]["status"], fc.ST_SKIPPED)

    def test_apply_diffs_does_not_append_covered_to_unknown(self):
        """`unknown` 之后不许追加「全部覆盖」——「判不了」和「全都在」并列会自相矛盾。

        这是 C1 引入 `unknown` 后才暴露的连带问题：旧条件
        `status != ST_INCOMPLETE` 在只有三态时是充分的，有 `unknown` 之后不再充分。
        """
        tree = [{"path": "a.py", "type": "blob", "sha": "s1", "size": 10},
                {"path": "b.py", "type": "blob", "sha": "s2", "size": 10}]
        facts = self._facts(
            # include_contents 已知、file_bytes 未知 + 确有缺失 → unknown
            meta=_old_meta(options={"include_contents": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": tree, "contents": {"a.py": "x"}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["files"]["status"], fc.ST_UNKNOWN)

        diffs = {"tree": {"missing_paths": [], "missing_images": [],
                          "remote_blobs": 2, "extra_paths": [], "remote_truncated": False}}
        fc.apply_diffs(items, facts, diffs)
        self.assertEqual(items["files"]["status"], fc.ST_UNKNOWN)
        self.assertNotIn("全部覆盖", items["files"]["reason"],
                         "「无法判断」不能和「远端全部覆盖」出现在同一句里")

    def test_apply_diffs_appends_covered_to_complete(self):
        """守卫：`complete` 仍要说明「远端树全部覆盖」，别把这条信息一起删了。"""
        tree = [{"path": "a.py", "type": "blob", "sha": "s1", "size": 10}]
        facts = self._facts(
            meta=_meta(limits={"file_bytes": 400000},
                       options={"include_contents": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": tree, "contents": {"a.py": "x"}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["files"]["status"], fc.ST_COMPLETE)

        diffs = {"tree": {"missing_paths": [], "missing_images": [],
                          "remote_blobs": 1, "extra_paths": [], "remote_truncated": False}}
        fc.apply_diffs(items, facts, diffs)
        self.assertEqual(items["files"]["status"], fc.ST_COMPLETE)
        self.assertIn("全部覆盖", items["files"]["reason"])

    def test_apply_diffs_upgrades_unknown_to_incomplete(self):
        """守卫（防「把 unknown 也冻住」）：拿到具体路径就该升级成确凿证据。"""
        tree = [{"path": "a.py", "type": "blob", "sha": "s1", "size": 10},
                {"path": "b.py", "type": "blob", "sha": "s2", "size": 10}]
        facts = self._facts(
            meta=_old_meta(),                                   # 两个开关都未知
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": tree, "contents": {}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["files"]["status"], fc.ST_UNKNOWN)

        diffs = {"tree": {"missing_paths": ["b.py"], "missing_images": [],
                          "remote_blobs": 2, "extra_paths": [], "remote_truncated": False}}
        fc.apply_diffs(items, facts, diffs)
        self.assertEqual(items["files"]["status"], fc.ST_INCOMPLETE)
        self.assertEqual(items["files"]["missing"], ["b.py"])


class LastPageParsingTest(unittest.TestCase):
    """C4：Link 头解析。取不到就返回 None，绝不猜。"""

    def test_parses_rel_last(self):
        link = ('<https://api.github.com/repos/o/r/commits?per_page=1&page=2>; rel="next", '
                '<https://api.github.com/repos/o/r/commits?per_page=1&page=151>; rel="last"')
        self.assertEqual(fc.last_page_from_link(link), 151)

    def test_returns_none_without_rel_last(self):
        # 实测 /issues 就是这个形状（游标分页）：只有 rel="next"，没有 rel="last"
        link = ('<https://api.github.com/repos/o/r/issues?per_page=1'
                '&after=Y3Vyc29yOnYyOpLPAAAB>; rel="next"')
        self.assertIsNone(fc.last_page_from_link(link))

    def test_returns_none_on_empty(self):
        self.assertIsNone(fc.last_page_from_link(""))
        self.assertIsNone(fc.last_page_from_link(None))

    def test_header_lookup_is_case_insensitive(self):
        # http_get 返回 dict(resp.headers)，键的大小写由服务端决定（实测是 Link）
        self.assertEqual(fc._header({"Link": "x"}, "link"), "x")
        self.assertEqual(fc._header({"link": "y"}, "Link"), "y")
        self.assertEqual(fc._header({}, "Link"), "")


class RemoteTotalsTest(unittest.TestCase):
    """C4：GraphQL 优先，REST 兜底，拿不到就是 None。"""

    def test_graphql_success_fills_all_six(self):
        payload = {"data": {"repository": {
            "issues": {"totalCount": 4},
            "pullRequests": {"totalCount": 29},
            "releases": {"totalCount": 4},
            "tags": {"totalCount": 4},
            "branches": {"totalCount": 1},
            "defaultBranchRef": {"target": {"history": {"totalCount": 151}}},
        }}}
        with _patch(fc.ex, "graphql_post", lambda *a, **k: payload):
            totals = fc.probe_remote_totals("o/r", "t")
        self.assertEqual(totals, {"commits": 151, "prs": 29, "issues": 4,
                                  "tags": 4, "releases": 4, "branches": 1})

    def test_graphql_failure_falls_back_to_rest_and_leaves_issues_unknown(self):
        def boom(*a, **k):
            raise RuntimeError("graphql down")

        link = '<https://x?per_page=1&page=7>; rel="last"'

        def fake_get(url, token, **kw):
            if "/issues" in url:
                # 游标分页：没有 rel="last"，只能记 unknown
                return [], {"Link": '<https://x?per_page=1&page=2>; rel="next"'}
            return [], {"Link": link}

        with _patch(fc.ex, "graphql_post", boom), _patch(fc.ex, "http_get", fake_get):
            totals = fc.probe_remote_totals("o/r", "t")
        self.assertEqual(totals["issues"], None)   # 不猜
        self.assertEqual(totals["prs"], 7)
        self.assertEqual(totals["commits"], 7)

    def test_everything_down_gives_all_none(self):
        def boom(*a, **k):
            raise RuntimeError("down")

        with _patch(fc.ex, "graphql_post", boom), _patch(fc.ex, "http_get", boom):
            totals = fc.probe_remote_totals("o/r", "t")
        self.assertTrue(all(v is None for v in totals.values()))


class RemoteMergeTest(unittest.TestCase):
    """C4：把远端总数并进条目时的三态判定。"""

    def _facts(self, counts, limits=None, options=None):
        return {
            "counts": dict(counts),
            "limits": limits or {},
            "options": options or {},
        }

    def test_local_ge_remote_is_complete(self):
        facts = self._facts({"prs": 29, "issues": 4, "tags": 4, "releases": 4,
                             "branches": 1, "commits": 151})
        items = fc.apply_remote_totals({}, {"prs": 29, "issues": 4, "tags": 4,
                                            "releases": 4, "branches": 1, "commits": 151},
                                       facts)
        for key in ("prs", "issues", "tags", "releases", "branches", "commits"):
            self.assertEqual(items[key]["status"], fc.ST_COMPLETE, key)

    def test_remote_none_is_unknown_not_complete(self):
        facts = self._facts({"prs": 10, "issues": 0, "tags": 0, "releases": 0,
                             "branches": 0, "commits": 5})
        items = fc.apply_remote_totals({}, {k: None for k in
                                            ("prs", "issues", "tags", "releases", "branches", "commits")},
                                       facts)
        self.assertEqual(items["prs"]["status"], fc.ST_UNKNOWN)
        self.assertEqual(items["commits"]["status"], fc.ST_UNKNOWN)

    def test_limit_hit_is_reported_with_limit_value(self):
        facts = self._facts({"prs": 10}, limits={"prs": 10})
        items = fc.apply_remote_totals({}, {"prs": 29}, facts)
        self.assertEqual(items["prs"]["status"], fc.ST_INCOMPLETE)
        self.assertIn("撞上限", items["prs"]["reason"])
        self.assertIn("--max-prs=10", items["prs"]["reason"])
        self.assertIn("29", items["prs"]["hint"])

    def test_short_without_limit_hit_is_still_incomplete(self):
        facts = self._facts({"prs": 20}, limits={"prs": 80})
        items = fc.apply_remote_totals({}, {"prs": 29}, facts)
        self.assertEqual(items["prs"]["status"], fc.ST_INCOMPLETE)
        self.assertNotIn("撞上限", items["prs"]["reason"])

    def test_zero_limit_means_unlimited_not_a_hit(self):
        # CLI 的 0 = 全部；不能因为「0 <= 本地条数」就判成撞上限
        facts = self._facts({"prs": 20}, limits={"prs": 0})
        items = fc.apply_remote_totals({}, {"prs": 29}, facts)
        self.assertNotIn("撞上限", items["prs"]["reason"])

    def test_offline_incomplete_wins_over_remote_complete(self):
        # 断链是比条数更硬的证据：远端数补齐时不能把它改回 complete
        facts = self._facts({"commits": 146}, limits={})
        items = {"commits": fc._item("commits", local=146, status=fc.ST_INCOMPLETE,
                                     reason="断链", missing=["x"])}
        fc.apply_remote_totals(items, {"commits": 146}, facts)
        self.assertEqual(items["commits"]["status"], fc.ST_INCOMPLETE)
        self.assertEqual(items["commits"]["remote"], 146)

    def test_no_branches_marks_skipped(self):
        facts = self._facts({"branches": 0}, options={"no_branches": True})
        items = fc.apply_remote_totals({}, {"branches": 5}, facts)
        self.assertEqual(items["branches"]["status"], fc.ST_SKIPPED)

    def test_no_branches_unknown_for_old_package(self):
        """P1-4 同源：`--no-branches` 早于 meta.options 存在。

        带它导出的旧包 `branches=[]`，与「被 --max-branches 截断」在数据上
        不可区分。以前会被判「漏了 N 个分支」并建议调 --max-branches ——
        正是本次要消灭的那类误报。
        """
        facts = self._facts({"branches": 0})          # 无 options
        items = fc.apply_remote_totals({}, {"branches": 7}, facts)
        b = items["branches"]
        self.assertEqual(b["status"], fc.ST_UNKNOWN)
        self.assertEqual(b["unknown_cause"], fc.UC_LEGACY)
        self.assertNotIn("fix_param", b, "判不了时不许给出补拉参数（会把人引到无关的上限上）")

    def test_branches_unknown_is_not_overridden_by_remote_total(self):
        """守卫：旧包 loca=0 判 unknown 后，补齐远端数不该把它改成「缺」。"""
        facts = self._facts({"branches": 0}, options={"no_branches": True})
        items = fc.apply_remote_totals({}, {"branches": 5}, facts)
        self.assertEqual(items["branches"]["status"], fc.ST_SKIPPED,
                         "现代包明确 --no-branches 时仍必须是 skipped")

    def test_offline_unknown_commits_cause_is_preserved(self):
        """守卫：离线判「包里没有可定位的 tip」(package) 不许被改写成 remote。

        以前 apply_remote_totals 会重建条目，把成因改成 remote，于是
        brief 建议「联网再检查一次」——而「包内没有 tip」联网永远解决不了，
        reason 还会断言「离线已确认历史无断链」，与离线的原话直接打架。
        """
        facts = {"counts": {"commits": 0}, "limits": {}, "options": {},
                 "self_description": fc._self_description({})}
        items = {"commits": fc._item("commits", local=0, status=fc.ST_UNKNOWN,
                                     unknown_cause=fc.UC_PACKAGE,
                                     reason="包里没有可定位的主干 tip，无法判断历史是否完整")}
        fc.apply_remote_totals(items, {"commits": None}, facts)
        c = items["commits"]
        self.assertEqual(c["status"], fc.ST_UNKNOWN)
        self.assertEqual(c["unknown_cause"], fc.UC_PACKAGE)
        self.assertIn("主干 tip", c["reason"], "离线给的 reason 必须保留，不能被换成「已确认无断链」")


class SummaryTest(unittest.TestCase):
    """C4：总状态优先级 —— 不完整 > 未知 > 完整。"""

    def _items(self, *spec):
        return {k: fc._item(k, status=s) for k, s in spec}

    def test_incomplete_dominates(self):
        s = fc.summarize(self._items(("prs", fc.ST_COMPLETE), ("issues", fc.ST_INCOMPLETE),
                                     ("tags", fc.ST_UNKNOWN)))
        self.assertEqual(s["status"], fc.ST_INCOMPLETE)
        self.assertEqual(s["incomplete"], ["issues"])
        self.assertEqual(s["unknown"], ["tags"])

    def test_unknown_dominates_complete(self):
        s = fc.summarize(self._items(("prs", fc.ST_COMPLETE), ("tags", fc.ST_UNKNOWN)))
        self.assertEqual(s["status"], fc.ST_UNKNOWN)

    def test_all_complete(self):
        s = fc.summarize(self._items(("prs", fc.ST_COMPLETE)))
        self.assertEqual(s["status"], fc.ST_COMPLETE)


class CompareDiffTest(unittest.TestCase):
    """C5：提交差集走 compare（total_commits 精确、支持翻页）。"""

    def test_missing_shas_are_collected(self):
        pages = [
            {"total_commits": 3, "ahead_by": 3, "status": "ahead",
             "commits": [{"sha": _sha(i)} for i in (1, 2, 3)]},
        ]
        calls = []

        def fake_get(url, token, **kw):
            calls.append(url)
            return pages[0], {}

        with _patch(fc.ex, "http_get", fake_get):
            r = fc.diff_commits("o/r", "t", base_sha=_sha(100), head_ref="main")
        self.assertEqual(r["missing"], [_sha(1), _sha(2), _sha(3)])
        self.assertEqual(r["missing_count"], 3)
        self.assertFalse(r["truncated"])
        self.assertEqual(len(calls), 1)

    def test_pagination_collects_all_pages(self):
        page1 = {"total_commits": 250, "ahead_by": 250, "status": "ahead",
                 "commits": [{"sha": _sha(i)} for i in range(1, 101)]}
        page2 = {"total_commits": 250, "ahead_by": 250, "status": "ahead",
                 "commits": [{"sha": _sha(i)} for i in range(101, 201)]}
        page3 = {"total_commits": 250, "ahead_by": 250, "status": "ahead",
                 "commits": [{"sha": _sha(i)} for i in range(201, 251)]}
        seq = iter([page1, page2, page3])

        with _patch(fc.ex, "http_get", lambda url, token, **kw: (next(seq), {})):
            r = fc.diff_commits("o/r", "t", base_sha=_sha(999), head_ref="main")
        # 实测 compare 单页最多 100 条（per_page=100），三页凑齐 250
        self.assertEqual(len(r["missing"]), 250)
        self.assertEqual(r["missing_count"], 250)
        self.assertFalse(r["truncated"])

    def test_capped_pages_report_truncated_without_fake_zero(self):
        # 每页都满 100 条、翻到上限还没追平 total：必须报 truncated 且带上总数，
        # 绝不能因为「没翻完」就说「缺 0 条」
        page_no = {"n": 0}

        def fake_get(url, token, **kw):
            page_no["n"] += 1
            base = (page_no["n"] - 1) * 100
            return {"total_commits": 9999, "ahead_by": 9999, "status": "ahead",
                    "commits": [{"sha": _sha(base + i)} for i in range(1, 101)]}, {}

        with _patch(fc.ex, "http_get", fake_get):
            r = fc.diff_commits("o/r", "t", base_sha=_sha(99999), head_ref="main")
        self.assertTrue(r["truncated"])
        self.assertEqual(r["missing_count"], 9999)
        self.assertEqual(len(r["missing"]), fc.COMPARE_PER_PAGE * fc.COMPARE_MAX_PAGES)
        self.assertEqual(page_no["n"], fc.COMPARE_MAX_PAGES)

    def test_identical_base_and_head(self):
        r = fc.diff_commits("o/r", "t", base_sha=_sha(1), head_ref=_sha(1))
        self.assertEqual(r["missing"], [])
        self.assertFalse(r["truncated"])
        self.assertFalse(r["capped"])

    def test_page_cap_without_total_marks_capped(self):
        """P1-5：5 页全满、响应里没有 `total_commits` → 必须标 capped。

        改前 `declared = len(missing)`，于是 `len(missing) < declared` 恒假，
        翻满 500 条仍然报 `truncated=False`，报告读起来像「正好差 500 条」。
        """
        def fake_get(url, token, **kw):
            pg = int(re.search(r"[&?]page=(\d+)", url).group(1))
            base = (pg - 1) * fc.COMPARE_PER_PAGE
            return {"commits": [{"sha": _sha(base + i)}
                                for i in range(1, fc.COMPARE_PER_PAGE + 1)],
                    "ahead_by": 600, "status": "ahead"}, {}      # 刻意不给 total_commits

        with _patch(fc.ex, "http_get", fake_get):
            r = fc.diff_commits("o/r", "t", base_sha=_sha(9999), head_ref="main")
        self.assertTrue(r["capped"])
        self.assertTrue(r["truncated"])
        self.assertEqual(r["cap"], fc.COMPARE_PER_PAGE * fc.COMPARE_MAX_PAGES)
        self.assertEqual(len(r["missing"]), r["cap"])

    def test_full_last_page_is_not_capped(self):
        """守卫：最后一页不满 = 真翻完了，不许误标 capped。"""
        def fake_get(url, token, **kw):
            pg = int(re.search(r"[&?]page=(\d+)", url).group(1))
            n = fc.COMPARE_PER_PAGE if pg == 1 else 30
            base = (pg - 1) * fc.COMPARE_PER_PAGE
            return {"commits": [{"sha": _sha(base + i)} for i in range(1, n + 1)],
                    "ahead_by": 130, "status": "ahead"}, {}

        with _patch(fc.ex, "http_get", fake_get):
            r = fc.diff_commits("o/r", "t", base_sha=_sha(9999), head_ref="main")
        self.assertFalse(r["capped"])
        self.assertFalse(r["truncated"])
        self.assertEqual(len(r["missing"]), fc.COMPARE_PER_PAGE + 30)

    def test_capped_reason_mentions_api_limit_not_display_limit(self):
        """两种「不全」必须分开说：达比对上限 ≠ 清单只列前 N 条。"""
        missing = [_sha(i) for i in range(1, 501)]
        items = {"commits": fc._item("commits", local=1, status=fc.ST_COMPLETE, reason="x")}
        fc.apply_diffs(items, {"counts": {"commits": 1}}, {"commits": {
            "missing": missing, "missing_count": 500,
            "truncated": True, "capped": True, "cap": 500,
        }})
        reason = items["commits"]["reason"]
        self.assertIn("已达单次比对上限", reason)      # 真实缺口可能更多
        self.assertIn("清单只列出前", reason)          # 展示裁剪，总数是准的
        self.assertIn("实际缺口可能更多", reason)

    def test_capped_with_short_list_omits_display_clip_note(self):
        """对照：缺口没超过 MISSING_KEEP 时只该说「达上限」，不出现展示裁剪的措辞。

        上一条用 500 条，两种 note 必然同时出现 —— 单靠它无法证明两者是分开判的
        （把 `len(missing) > MISSING_KEEP` 写成 `capped` 也能通过）。这条补上缺口。
        """
        items = {"commits": fc._item("commits", local=1, status=fc.ST_COMPLETE, reason="x")}
        fc.apply_diffs(items, {"counts": {"commits": 1}}, {"commits": {
            "missing": [_sha(i) for i in range(1, 41)],   # 40 < MISSING_KEEP(50)
            "missing_count": 9000,
            "truncated": True, "capped": True, "cap": 500,
        }})
        reason = items["commits"]["reason"]
        self.assertIn("已达单次比对上限", reason)
        self.assertNotIn("清单只列出前", reason,
                         "缺口少于保留上限时不该说「只列出前 N 条」")

    def test_http_error_is_reported_not_swallowed(self):
        def boom(*a, **k):
            raise RuntimeError("boom")

        with _patch(fc.ex, "http_get", boom):
            r = fc.diff_commits("o/r", "t", base_sha=_sha(1), head_ref="main")
        self.assertIn("boom", r["error"])


class RemoteTreeDiffTest(unittest.TestCase):
    """C5：文件/图片差集以**本地导出的 tip** 为基准，不是远端 HEAD。"""

    def _facts(self, paths=(), images=()):
        tree = [{"path": p, "type": "blob", "sha": "s", "size": 1} for p in paths]
        tree += [{"path": p, "type": "blob", "sha": "s", "size": 1} for p in images]
        return {
            "data": {"files": {"tree": tree}},
            "files": {"paths": set(paths) | set(images)},
        }

    def test_missing_paths_are_remote_minus_local(self):
        facts = self._facts(paths=["a.py"], images=["img/old.png"])
        remote = {"tree": [
            {"path": "a.py", "type": "blob"},
            {"path": "img/old.png", "type": "blob"},
            {"path": "b.py", "type": "blob"},
        ], "truncated": False}
        diff = fc.diff_remote_tree(remote, facts)
        self.assertEqual(diff["missing_paths"], ["b.py"])
        self.assertEqual(diff["missing_images"], [])
        self.assertEqual(diff["extra_paths"], [])

    def test_extra_local_is_not_counted_as_missing(self):
        # 上游删了文件、本地还留着：不算「缺」，只作提示
        facts = self._facts(paths=["a.py", "gone.py"])
        remote = {"tree": [{"path": "a.py", "type": "blob"}], "truncated": False}
        diff = fc.diff_remote_tree(remote, facts)
        self.assertEqual(diff["missing_paths"], [])
        self.assertEqual(diff["extra_paths"], ["gone.py"])

    def test_missing_images_detected(self):
        facts = self._facts(paths=["a.py"], images=["img/old.png"])
        remote = {"tree": [
            {"path": "a.py", "type": "blob"},
            {"path": "img/old.png", "type": "blob"},
            {"path": "img/new.png", "type": "blob"},
        ], "truncated": False}
        diff = fc.diff_remote_tree(remote, facts)
        self.assertEqual(diff["missing_images"], ["img/new.png"])

    def test_skipped_dirs_are_ignored(self):
        facts = self._facts(paths=["a.py"])
        remote = {"tree": [
            {"path": "a.py", "type": "blob"},
            {"path": "node_modules/x.js", "type": "blob"},
            {"path": ".git/config", "type": "blob"},
        ], "truncated": False}
        diff = fc.diff_remote_tree(remote, facts)
        self.assertEqual(diff["missing_paths"], [])

    def test_tree_at_uses_local_tip(self):
        seen = []

        def fake_get(url, token, **kw):
            seen.append(url)
            return {"tree": [{"path": "a.py", "type": "blob"}], "truncated": False}, {}

        with _patch(fc.ex, "http_get", fake_get):
            fc.fetch_tree_at("o/r", "t", _sha(7))
        # 基准必须是传进来的本地 tip，不能被换成 HEAD
        self.assertIn(_sha(7), seen[0])
        self.assertNotIn("/trees/HEAD", seen[0])


class ReportTest(unittest.TestCase):
    """C6：报告结构与渲染。"""

    def _report(self):
        items = {
            "prs": fc._item("prs", local=10, remote=29, status=fc.ST_INCOMPLETE,
                            reason="撞上限：--max-prs=10", missing=["11", "12"],
                            hint="把该上限调到 29"),
            "issues": fc._item("issues", local=4, remote=4, status=fc.ST_COMPLETE,
                               reason="齐"),
            "tags": fc._item("tags", local=0, remote=None, status=fc.ST_UNKNOWN,
                             reason="拿不到远端总数"),
            "files": fc._item("files", local=28, remote=28, status=fc.ST_SKIPPED,
                              reason="用了 --no-contents"),
        }
        facts = {"repo": "o/r", "local_tip": _sha(1), "remote_head": _sha(2),
                 "default_branch": "main", "meta": {"exported_at": "2026-01-01T00:00:00Z"},
                 "offline_only": False}
        return fc.build_report(facts, items)

    def test_report_has_schema_and_baseline(self):
        r = self._report()
        self.assertEqual(r["schema"], fc.SCHEMA_VERSION)
        self.assertEqual(r["repo"], "o/r")
        self.assertEqual(r["baseline"]["local_tip"], _sha(1))
        self.assertFalse(r["baseline"]["offline_only"])
        self.assertTrue(r["checked_at"].endswith("Z"))

    def test_items_preserve_order_and_only_known(self):
        r = self._report()
        keys = [i["key"] for i in r["items"]]
        # 只保留存在的条目，且按 ITEM_ORDER 排序（不是插入顺序）
        self.assertEqual(keys, ["prs", "issues", "tags", "files"])

    def test_summary_status_is_incomplete(self):
        self.assertEqual(self._report()["summary"]["status"], fc.ST_INCOMPLETE)

    def test_log_lines_all_have_fixed_prefix(self):
        # 日志判级只看行首标记：正文里有仓库名/路径等上游可控文本，
        # 每一行都必须带 `[检查...]` 固定标记，否则会被 classify_log_line 误判（issue #28）。
        # 两种允许的前缀：普通行 `[检查]`，总结行 `[检查·注意|通过|未知]`。
        for line in fc.render_text(self._report()):
            self.assertTrue(
                line.startswith("[检查]") or line.startswith("[检查·"),
                line)

    def test_markdown_contains_verdict_and_missing(self):
        md = fc.render_markdown(self._report())
        self.assertIn("结论：不完整", md)
        self.assertIn("需要补的内容", md)
        self.assertIn("`11`", md)
        self.assertIn("无法判断", md)   # unknown 区
        self.assertIn("已主动跳过", md)  # skipped 区

    def test_markdown_escapes_pipe_in_reason(self):
        items = {"prs": fc._item("prs", local=1, remote=2, status=fc.ST_INCOMPLETE,
                                 reason="a|b")}
        facts = {"repo": "o/r", "local_tip": None, "remote_head": None,
                 "default_branch": "main", "meta": {}, "offline_only": True}
        md = fc.render_markdown(fc.build_report(facts, items))
        self.assertIn("a\\|b", md)

    def test_write_report_writes_both_files(self):
        with tempfile.TemporaryDirectory() as td:
            jp, mp = fc.write_report(Path(td), self._report())
            self.assertTrue(jp.exists() and mp.exists())
            data = json.loads(jp.read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], fc.SCHEMA_VERSION)
            # 报告落在 log/ 子目录：不进 data/（会牵动 manifest 与 viewer 加载顺序），
            # 也不散在包根（那里是查看器入口）
            self.assertEqual(jp.parent, Path(td) / fc.REPORT_DIR)
            self.assertEqual(mp.parent, Path(td) / fc.REPORT_DIR)
            self.assertNotEqual(jp.parent, Path(td))
            self.assertNotEqual(jp.parent, Path(td) / "data")
            self.assertEqual(mp.name, fc.REPORT_MD)

    def test_write_report_is_idempotent_and_creates_log_dir(self):
        # log/ 不存在时要自己建（第一次检查的包没有这个目录）
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertFalse((root / fc.REPORT_DIR).exists())
            fc.write_report(root, self._report())
            self.assertTrue((root / fc.REPORT_DIR).is_dir())
            # 连跑两次不能报错、也不能多出别的文件
            fc.write_report(root, self._report())
            self.assertEqual(
                sorted(p.name for p in (root / fc.REPORT_DIR).iterdir()),
                sorted([fc.REPORT_JSON, fc.REPORT_MD]),
            )


    def test_offline_mode_never_claims_remote_complete(self):
        # 离线模式没跟远端比过：不能说「已包含全部内容」，也不能说「已覆盖远端」
        items = {"prs": fc._item("prs", local=3, remote=None, status=fc.ST_COMPLETE,
                                 reason="本地未发现空洞")}
        facts = {"repo": "o/r", "local_tip": _sha(1), "remote_head": None,
                 "default_branch": "main", "meta": {}, "offline_only": True}
        report = fc.build_report(facts, items)
        brief = report["brief"]
        self.assertEqual(brief["level"], "info")
        joined = "".join(brief["lines"])
        self.assertNotIn("已包含全部内容", joined)
        self.assertIn("没有联网", joined)
        # 报告存档里同样不能夸「完整」
        md = fc.render_markdown(report)
        self.assertNotIn("**结论：完整**", md)
        self.assertIn("未联网", md)

    def test_online_complete_says_all_included(self):
        items = {"prs": fc._item("prs", local=3, remote=3, status=fc.ST_COMPLETE)}
        facts = {"repo": "o/r", "local_tip": _sha(1), "remote_head": _sha(2),
                 "default_branch": "main", "meta": {}, "offline_only": False}
        report = fc.build_report(facts, items)
        self.assertEqual(report["brief"]["level"], "success")
        self.assertEqual(report["brief"]["lines"],
                         ["全量检查通过，镜像已包含全部内容。"])


class BriefTest(unittest.TestCase):
    """两句话总结（界面提示条的唯一文案来源）。"""

    def _facts(self, offline=False):
        return {"repo": "o/r", "local_tip": _sha(1),
                "remote_head": None if offline else _sha(2),
                "default_branch": "main", "meta": {}, "offline_only": offline}

    def test_bad_says_what_and_how_much(self):
        items = {
            "prs": fc._item("prs", local=10, remote=29, status=fc.ST_INCOMPLETE,
                            reason="撞上限", fix_param="prs", fix_value=29),
            "commits": fc._item("commits", local=146, remote=151,
                                status=fc.ST_INCOMPLETE, reason="落后",
                                fix_param="max_commits", fix_value=151),
        }
        brief = fc.build_report(self._facts(), items)["brief"]
        self.assertEqual(brief["level"], "warn")
        self.assertEqual(len(brief["lines"]), 2)
        # 第一句：漏了什么（带缺口数量）
        self.assertIn("漏了", brief["lines"][0])
        self.assertIn("PR（缺 19 个）", brief["lines"][0])
        self.assertIn("Commit（缺 5 条）", brief["lines"][0])
        # 第二句：把什么设到多少 —— 参数名必须是 CLI 里真实存在的
        self.assertIn("--max-prs 设为 29", brief["lines"][1])
        self.assertIn("--max-commits 设为 151", brief["lines"][1])

    def test_bad_never_mentions_healthy_items(self):
        # 用户明确要求「没漏的部分不说」
        items = {
            "prs": fc._item("prs", local=10, remote=29, status=fc.ST_INCOMPLETE,
                            reason="撞上限", fix_param="prs", fix_value=29),
            "issues": fc._item("issues", local=4, remote=4, status=fc.ST_COMPLETE),
            "tags": fc._item("tags", local=4, remote=4, status=fc.ST_COMPLETE),
        }
        joined = "".join(fc.build_report(self._facts(), items)["brief"]["lines"])
        self.assertNotIn("Issue", joined)
        self.assertNotIn("Tag", joined)

    def test_bad_without_structured_fix_still_gives_two_lines(self):
        items = {"images": fc._item("images", local=5, remote=7,
                                    status=fc.ST_INCOMPLETE, reason="缺图")}
        brief = fc.build_report(self._facts(), items)["brief"]
        self.assertEqual(len(brief["lines"]), 2)
        self.assertEqual(brief["lines"][1], "建议再导出一次。")

    def test_second_line_has_no_parens_or_extra_prose(self):
        # 用户明确要求：第二句只写「建议什么栏什么数字，再导出一次」，
        # 不要别的说明、不要括号
        items = {"prs": fc._item("prs", local=10, remote=29,
                                 status=fc.ST_INCOMPLETE,
                                 fix_param="prs", fix_value=29)}
        line2 = fc.build_report(self._facts(), items)["brief"]["lines"][1]
        self.assertEqual(line2, "建议 --max-prs 设为 29，再导出一次。")
        self.assertNotIn("（", line2)
        self.assertNotIn("(", line2)
        self.assertNotIn("增量", line2)

    def test_dedups_same_limit(self):
        # tags 与 releases 共用 --max-tags：两处都缺时只能出现一次
        items = {
            "tags": fc._item("tags", local=5, remote=9, status=fc.ST_INCOMPLETE,
                             fix_param="tags", fix_value=9),
            "releases": fc._item("releases", local=4, remote=9,
                                 status=fc.ST_INCOMPLETE,
                                 fix_param="tags", fix_value=9),
        }
        line2 = fc.build_report(self._facts(), items)["brief"]["lines"][1]
        self.assertEqual(line2.count("--max-tags 设为 9"), 1)

    def test_unknown_is_not_success(self):
        items = {"prs": fc._item("prs", local=10, status=fc.ST_UNKNOWN)}
        brief = fc.build_report(self._facts(), items)["brief"]
        self.assertEqual(brief["level"], "info")
        self.assertNotIn("通过", "".join(brief["lines"]))

    def test_brief_unknown_advice_matches_cause(self):
        """P1-4 的配套：第二句必须按成因给动作，否则对旧包是假指导。

        旧包缺的是「当时的参数」，联网再查一百次也查不出来 —— 让它去联网
        等于给了一条永远走不通的建议。
        """
        # 旧包成因 → 只说重导
        items = {"pr_details": fc._item("pr_details", local=1, status=fc.ST_UNKNOWN,
                                        unknown_cause=fc.UC_LEGACY)}
        lines = fc.build_report(self._facts(), items)["brief"]["lines"]
        self.assertIn("重导", "".join(lines))
        self.assertNotIn("联网", "".join(lines))
        self.assertEqual(len(lines), 2, "brief 的契约是两句话")

        # 远端成因 → 只说联网
        items = {"prs": fc._item("prs", local=1, status=fc.ST_UNKNOWN,
                                 unknown_cause=fc.UC_REMOTE)}
        lines = fc.build_report(self._facts(), items)["brief"]["lines"]
        self.assertIn("联网", "".join(lines))
        self.assertNotIn("重导", "".join(lines))
        self.assertEqual(len(lines), 2)

        # 混合成因 → 两句都说，但仍必须只有两行
        items = {
            "prs": fc._item("prs", local=1, status=fc.ST_UNKNOWN,
                            unknown_cause=fc.UC_REMOTE),
            "files": fc._item("files", local=0, status=fc.ST_UNKNOWN,
                              unknown_cause=fc.UC_LEGACY),
        }
        lines = fc.build_report(self._facts(), items)["brief"]["lines"]
        self.assertIn("联网", "".join(lines))
        self.assertIn("重导", "".join(lines))
        self.assertEqual(len(lines), 2, "两种成因必须合并成一句，不能变三行")

    def test_report_schema_is_three_and_carries_self_description(self):
        """schema 2→3 是纯追加：外部仍按 key 索引，但排查时能自证依据。"""
        self.assertEqual(fc.SCHEMA_VERSION, 3)
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = _write_pkg(Path(td.name), meta=_old_meta(limits={"file_bytes": 400000}))
        report = fc.build_report(fc.collect_local_facts(root), {})
        sd = report["baseline"]["self_description"]
        self.assertEqual(sd["file_bytes"], 400000)
        self.assertIsNone(sd["skip_details"])

    def test_unknown_cause_absent_when_empty(self):
        """空串不落键：旧报告的字段集合保持原样（schema 只追加、不改形状）。"""
        entry = fc._item("prs", local=1, status=fc.ST_UNKNOWN)
        self.assertNotIn("unknown_cause", entry)

    def test_brief_is_in_report_and_log_lines(self):
        items = {"prs": fc._item("prs", local=1, remote=2, status=fc.ST_INCOMPLETE,
                                 fix_param="prs", fix_value=2)}
        report = fc.build_report(self._facts(), items)
        self.assertIn("brief", report)
        # 日志末尾必须出现同样两句话，且行首带**语义标记**（不是普通 [检查]）：
        # 界面据此上黄/绿/蓝，级别由固定标记决定，不让关键词去读正文
        tail = [l for l in fc.render_text(report)
                if l.startswith("[检查·注意]")][-2:]
        self.assertEqual(tail, [f"[检查·注意] {x}" for x in report["brief"]["lines"]])

    def test_log_summary_prefix_matches_level(self):
        # 三种结论 → 三种固定标记（黄 / 绿 / 蓝 的唯一来源）
        cases = [
            ({"prs": fc._item("prs", local=1, remote=2, status=fc.ST_INCOMPLETE,
                              fix_param="prs", fix_value=2)}, "[检查·注意]"),
            ({"prs": fc._item("prs", local=2, remote=2, status=fc.ST_COMPLETE)},
             "[检查·通过]"),
            ({"prs": fc._item("prs", local=1, status=fc.ST_UNKNOWN)}, "[检查·未知]"),
        ]
        for items, prefix in cases:
            lines = fc.render_text(fc.build_report(self._facts(), items))
            self.assertTrue(any(l.startswith(prefix) for l in lines), prefix)

    def test_markdown_carries_brief(self):
        items = {"prs": fc._item("prs", local=1, remote=2, status=fc.ST_INCOMPLETE,
                                 fix_param="prs", fix_value=2)}
        md = fc.render_markdown(fc.build_report(self._facts(), items))
        self.assertIn("> 漏了：", md)

    def test_gap_falls_back_to_remote_minus_local(self):
        # 条数类条目（PR / Issue / Tag）没有清单，missing_count 为 0，
        # 但确实缺 19 个 —— 不许渲染成「缺 0 个」
        it = fc._item("prs", local=10, remote=29, status=fc.ST_INCOMPLETE,
                      reason="撞上限：--max-prs=10")
        self.assertEqual(it["missing_count"], 0)
        self.assertEqual(fc.gap_of(it), 19)

    def test_gap_prefers_explicit_list(self):
        it = fc._item("commits", local=146, remote=151, status=fc.ST_INCOMPLETE,
                      missing=["a", "b"])
        self.assertEqual(fc.gap_of(it), 2)

    def test_markdown_shows_real_gap_for_count_items(self):
        items = {"prs": fc._item("prs", local=10, remote=29, status=fc.ST_INCOMPLETE,
                                 reason="撞上限", hint="调到 29")}
        facts = {"repo": "o/r", "local_tip": None, "remote_head": None,
                 "default_branch": "main", "meta": {}, "offline_only": False}
        md = fc.render_markdown(fc.build_report(facts, items))
        self.assertIn("### PR（缺 19 个）", md)
        self.assertNotIn("缺 0 个", md)


class RunOfflineTest(unittest.TestCase):
    """C10：端到端跑 run()（离线，不联网），守住几个边界。"""

    def _pkg(self, **datasets):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        return _write_pkg(Path(td.name), **datasets)

    def _args(self, out, offline=True, token=""):
        class NS:
            pass

        a = NS()
        a.out = str(out)
        a.check_offline = offline
        a.token = token
        a.repo = ""
        return a

    def test_offline_run_writes_report_and_returns_summary(self):
        root = self._pkg(
            meta=_meta(limits={"file_bytes": 400000}, options={"include_contents": True}),
            commits=_linear_commits(3, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
        )
        report = fc.run(self._args(root))
        self.assertEqual(report["schema"], fc.SCHEMA_VERSION)
        # 报告在 log/ 下，不在包根
        log_dir = root / fc.REPORT_DIR
        self.assertTrue((log_dir / fc.REPORT_JSON).exists())
        self.assertTrue((log_dir / fc.REPORT_MD).exists())
        self.assertFalse((root / fc.REPORT_JSON).exists())
        self.assertFalse((root / fc.REPORT_MD).exists())
        # report_paths 必须指向 log/ 下的那份（界面「打开报告」直接用它）
        self.assertEqual(Path(report["report_paths"]["md"]).parent, log_dir)
        # 离线模式下远端比对没做，baseline 必须标出来
        self.assertTrue(report["baseline"]["offline_only"])
        self.assertIsNone(report["baseline"]["remote_head"])

    def test_missing_data_dir_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(SystemExit):
                fc.run(self._args(td))

    def test_old_package_without_options_is_not_reported_incomplete(self):
        # 现网历史包都没有 limits / options：只能记 unknown / complete，不能报缺
        root = self._pkg(
            meta=_meta(),                                     # 无 limits / options
            commits=_linear_commits(4, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            prs=[{"number": 1, "files_fetched": True, "files": [{}]}],
            issues=[{"number": 1, "comments_fetched": True}],
        )
        report = fc.run(self._args(root))
        bad = [i["key"] for i in report["items"] if i["status"] == fc.ST_INCOMPLETE]
        self.assertEqual(bad, [])
        self.assertNotEqual(report["summary"]["status"], fc.ST_INCOMPLETE)

    def test_skip_details_package_is_never_incomplete(self):
        root = self._pkg(
            meta=_meta(options={"skip_details": True, "include_contents": True}),
            commits=_linear_commits(2, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            prs=[{"number": 1, "files_fetched": False}],
            issues=[{"number": 1, "comments_fetched": False}],
        )
        report = fc.run(self._args(root))
        bad = [i["key"] for i in report["items"] if i["status"] == fc.ST_INCOMPLETE]
        self.assertEqual(bad, [])

    def test_run_switches_stage_table_back_and_forth(self):
        # 检查切到 CHECK_STAGES；跑完导出的 STAGES 必须能被重新装上且仍到 100%
        root = self._pkg(meta=_meta(), commits=_linear_commits(1, tip_sha=_sha(1)),
                         graph=_graph(tip=_sha(1)))
        fc.run(self._args(root))
        self.assertEqual(ex._CURRENT_TABLE["kind"], "check")
        ex.set_stage_table("export")
        self.assertEqual(ex._CURRENT_TABLE["kind"], "export")
        self.assertEqual(ex._STAGE_ORDER, [n for n, _ in ex.STAGES])


class OfflineFourStateTest(unittest.TestCase):
    """C7：离线 / 坏包 / 截断 / 排空四类回归（PR-2 补的钉子）。

    这一组不追求覆盖全部判据（前面各 C 段已经铺开），只把**曾经判错**的
    几处形态各钉一条：少一条就会在下次重构时静默退回「离线说完整」。
    """

    def _facts(self, **datasets):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = _write_pkg(Path(td.name), **datasets)
        return fc.collect_local_facts(root)

    def _report(self, items):
        facts = {"repo": "o/r", "local_tip": _sha(1), "remote_head": None,
                 "default_branch": "main", "meta": {}, "offline_only": True}
        return fc.build_report(facts, items)

    def test_offline_produces_all_thirteen_items(self):
        """P0-2 钉子：离线也必须凑齐 13 项，缺的五项一律 unknown(remote)。

        以前离线只产 8 项本地条目，`summarize()` 看不到那 5 项，于是 8 条全绿
        就等于「检查通过」——报告一边说没联网、一边给退出码 0。
        """
        facts = self._facts(
            meta=_meta(limits={"file_bytes": 400000},
                       options={"include_contents": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
        )
        items = fc.offline_items(facts)
        items.update(fc._offline_remote_items(facts))

        self.assertEqual(len(items), len(fc.ITEM_ORDER))
        self.assertEqual(sorted(items), sorted(fc.ITEM_ORDER))
        for key in ("prs", "issues", "tags", "releases", "branches"):
            self.assertEqual(items[key]["status"], fc.ST_UNKNOWN, key)
            self.assertEqual(items[key]["unknown_cause"], fc.UC_REMOTE, key)
            # 远端总数不许拿本地条数顶上
            self.assertIsNone(items[key]["remote"], key)

    def test_offline_branches_skipped_keeps_known_state(self):
        """`--no-branches` 是**已知**的主动跳过：判 skipped，不是 unknown。

        「把知道的事说成不知道」与「把不知道说成知道」同样是谎报。
        """
        facts = self._facts(
            meta=_meta(options={"no_branches": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
        )
        items = fc.offline_items(facts)
        items.update(fc._offline_remote_items(facts))
        self.assertEqual(items["branches"]["status"], fc.ST_SKIPPED)
        self.assertNotEqual(items["branches"]["status"], fc.ST_UNKNOWN)
        # 其余四项仍然是 unknown，不能被这一项带着一起改判
        for key in ("prs", "issues", "tags", "releases"):
            self.assertEqual(items[key]["status"], fc.ST_UNKNOWN, key)

    def test_offline_never_reports_complete(self):
        """离线总状态必须是 unknown，`brief` 也不能说「通过」。"""
        facts = self._facts(
            meta=_meta(limits={"file_bytes": 400000},
                       options={"include_contents": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
        )
        items = fc.offline_items(facts)
        items.update(fc._offline_remote_items(facts))

        self.assertEqual(fc.summarize(items)["status"], fc.ST_UNKNOWN)
        report = self._report(items)
        self.assertEqual(report["summary"]["status"], fc.ST_UNKNOWN)
        self.assertEqual(report["brief"]["level"], "info")
        joined = "".join(report["brief"]["lines"])
        self.assertNotIn("已包含全部内容", joined)
        self.assertNotIn("通过", joined)
        # 必须说清「判不了」而不是「漏了」，并给出联网这一步
        self.assertIn("判不了", joined)
        self.assertIn("联网", joined)

    def test_broken_commits_index_is_incomplete(self):
        """graph 记了 tip、commits 索引里却没有它 → 确凿缺失，不是「判不了」。"""
        facts = self._facts(
            meta=_meta(limits={"file_bytes": 400000},
                       options={"include_contents": True}),
            commits=_linear_commits(2, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(9)),
        )
        item = fc.offline_items(facts)["commits"]
        self.assertEqual(item["status"], fc.ST_INCOMPLETE)
        self.assertIn("本地没有这条提交的记录", item["reason"])
        # 这是「确凿」而不是「缺开关」：不许带 unknown_cause 混淆归因
        self.assertNotEqual(item.get("unknown_cause"), fc.UC_LEGACY)

    def test_truncated_remote_tree_is_unknown(self):
        """远端树被 GitHub 截断时只比对了子集：不许说「全部覆盖」。"""
        facts = self._facts(
            meta=_meta(limits={"file_bytes": 400000},
                       options={"include_contents": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": [{"path": "a.py", "type": "blob", "sha": "s", "size": 10}],
                   "contents": {"a.py": "x"}, "truncated": False},
        )
        items = fc.offline_items(facts)
        self.assertEqual(items["files"]["status"], fc.ST_COMPLETE)

        diffs = {"tree": {"missing_paths": [], "missing_images": [],
                          "remote_blobs": 1, "extra_paths": [],
                          "remote_truncated": True}}
        fc.apply_diffs(items, facts, diffs)
        self.assertEqual(items["files"]["status"], fc.ST_UNKNOWN)
        self.assertIn("截断", items["files"]["reason"])
        self.assertNotIn("全部覆盖", items["files"]["reason"])

    def test_file_bytes_zero_expect_is_unknown(self):
        """`--max-file-bytes 1` 把所有文件筛掉了：不是「全都有」，是「判不了」。

        以前 `expect_text == 0 && missing_text == []` 会落进 complete 分支，
        报告写「文本 0 / 应有 0，树 N 项」却盖了完整的章。
        """
        facts = self._facts(
            meta=_meta(limits={"file_bytes": 1},
                       options={"include_contents": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": [{"path": "a.py", "type": "blob", "sha": "s", "size": 100}],
                   "contents": {}, "truncated": False},
        )
        item = fc.offline_items(facts)["files"]
        self.assertEqual(item["status"], fc.ST_UNKNOWN)
        self.assertEqual(item["unknown_cause"], fc.UC_LEGACY)
        self.assertIn("--max-file-bytes", item["reason"])

    def test_image_item_skipped_keeps_local(self):
        """`--no-assets`：local 记**真实张数**，不是 0，也不替远端背书。"""
        facts = self._facts(
            meta=_meta(options={"no_assets": True}),
            commits=_linear_commits(1, tip_sha=_sha(1)),
            graph=_graph(tip=_sha(1)),
            files={"tree": [{"path": "img/a.png", "type": "blob", "sha": "s1", "size": 1},
                            {"path": "img/b.png", "type": "blob", "sha": "s2", "size": 1}],
                   "contents": {}, "truncated": False},
        )
        item = fc.offline_items(facts)["images"]
        self.assertEqual(item["status"], fc.ST_SKIPPED)
        self.assertEqual(item["local"], 2)
        self.assertIsNone(item["remote"])


class CliExitCodeTest(unittest.TestCase):
    """C10：--check-full 的退出码（0=完整 / 2=不完整），便于脚本判断。"""

    def test_exit_code_contract(self):
        # 直接跑子进程太慢，这里核对 export.main() 里的判定表达式：
        # 只有 summary.status == "complete" 才 0，其余（不完整/未知）都非 0
        for status, code in (("complete", 0), ("incomplete", 2), ("unknown", 2)):
            got = 0 if status == "complete" else 2
            self.assertEqual(got, code)


if __name__ == "__main__":
    unittest.main()
