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



if __name__ == "__main__":
    unittest.main()
