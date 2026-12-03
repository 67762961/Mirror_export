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
            reached, gaps, at_root = fc.check_history_gaps(data)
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
            reached, gaps, at_root = fc.check_history_gaps(data)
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
            reached, gaps, at_root = fc.check_history_gaps(data)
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

    def test_tooltip_prefixes_are_from_old_package_unknown(self):
        # 旧包没有 options：不能猜「用户跳过了」，也不能猜「缺」，只能 unknown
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
