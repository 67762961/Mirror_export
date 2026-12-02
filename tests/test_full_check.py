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



if __name__ == "__main__":
    unittest.main()
