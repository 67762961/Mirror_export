# -*- coding: utf-8 -*-
"""PR-4 引入的数据语义契约（P0-3 / P0-5 / P1-4 + P2 九条）。

改 `paginate` / `map_commit` / `backfill_pr_stats` / `pr_files_done` /
`is_textish` / `load_asset_index` / `save_asset_index` /
`resolve_attachment_aliases` 前先读：

1. **没问过就编数字**是这里反复出现的一类缺陷：`map_pr` 写 `or 0`、`map_commit`
   写 `files: []`、`paginate` 切完片不吭声、`compare` 裁完不标记——共同点都是
   「上游没给答案，我们却写了一个确定的答案」，下游再也分不出「没有」与「未知」。
2. **抓失败 ≠ 空结果**：失败必须留痕（`None` / 标记 / `[warn]`），不能固化成空。
3. **截断必须说**：撞上 `--max-*`、200 条评论、100 条 compare 都要能被看见。

全部离线，不联网。
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402


class PaginatedTruncationTest(unittest.TestCase):
    """分页撞上限时必须有可读的截断标记。"""

    def setUp(self):
        ex.reset_cancel()
        self._orig = ex.http_get
        self.addCleanup(self._restore)

    def _restore(self):
        ex.http_get = self._orig
        ex.reset_cancel()

    def _fake_pages(self, total_pages=3, per=100):
        def fake(url, token, *a, **k):
            page = int(url.rsplit("page=", 1)[-1])
            if page > total_pages:
                return [], {}
            return ([{"n": (page - 1) * per + i} for i in range(per)], {})
        ex.http_get = fake

    def test_result_is_still_a_list(self):
        """10 处调用点与既有测试都按 list 用，容器必须仍是 list。"""
        self._fake_pages()
        r = ex.paginate("https://api.github.com/x", "t", 150, "t")
        self.assertIsInstance(r, list)
        self.assertEqual(len(r), 150)

    def test_truncated_when_hitting_max(self):
        self._fake_pages()
        r = ex.paginate("https://api.github.com/x", "t", 150, "t")
        self.assertTrue(r.truncated)

    def test_not_truncated_when_under_max(self):
        self._fake_pages(total_pages=1)
        r = ex.paginate("https://api.github.com/x", "t", 500, "t")
        self.assertEqual(len(r), 100)
        self.assertFalse(r.truncated)

    def test_zero_means_unlimited_and_never_truncated(self):
        self._fake_pages(total_pages=2)
        r = ex.paginate("https://api.github.com/x", "t", 0, "t")
        self.assertEqual(len(r), 200)
        self.assertFalse(r.truncated)

    def test_skipping_variant_reports_truncation(self):
        self._fake_pages()
        r = ex.paginate_skipping("https://api.github.com/x", "t", 50, "t")
        self.assertEqual(len(r), 50)
        self.assertTrue(r.truncated)

    def test_slice_degrades_to_plain_list(self):
        """切片丢掉标记是已知取舍（见 Paginated 的 docstring），钉住它。"""
        self._fake_pages()
        r = ex.paginate("https://api.github.com/x", "t", 150, "t")
        self.assertIs(type(r[10:20]), list)
        self.assertFalse(hasattr(r[10:20], "truncated"))

    def test_exact_limit_but_naturally_ended_is_not_truncated(self):
        """上游正好等于上限、且本页不满 100 条 → 已经到底，不许报「可能还有更多」。"""
        def fake(url, token, *a, **k):
            return ([{"n": i} for i in range(40)], {})
        ex.http_get = fake
        r = ex.paginate("https://api.github.com/x", "t", 40, "t")
        self.assertEqual(len(r), 40)
        self.assertFalse(r.truncated, "正好 40 条且本页不满 100 时不该判截断")

    def test_exact_limit_with_full_page_stays_truncated(self):
        """正好 100 条且本页满 100：没问过下一页，只能算「可能还有更多」。"""
        def fake(url, token, *a, **k):
            return ([{"n": i} for i in range(100)], {}) if url.endswith("page=1") else ([], {})
        ex.http_get = fake
        r = ex.paginate("https://api.github.com/x", "t", 100, "t")
        self.assertEqual(len(r), 100)
        self.assertTrue(r.truncated, "满页退出时信息不足，必须保守地标截断")

    def test_capped_is_recorded_separately(self):
        """10000 条保护上限与 --max-* 截断是两件事，标记必须分开。"""
        def fake(url, token, *a, **k):
            return ([{"n": i} for i in range(100)], {})
        ex.http_get = fake
        r = ex.paginate("https://api.github.com/x", "t", 0, "t")
        self.assertTrue(r.capped, "翻到 10000 条保护上限时 capped 必须为真")
        self.assertFalse(r.truncated, "capped 不该被当成 --max-* 截断")

    def test_skipping_exact_limit_naturally_ended(self):
        """paginate_skipping 同样按事实判定：正好凑满且是最后一页不算截断。"""
        def fake(url, token, *a, **k):
            return ([{"n": i} for i in range(10)], {}) if url.endswith("page=1") else ([], {})
        ex.http_get = fake
        r = ex.paginate_skipping("https://api.github.com/x", "t", 10, "t")
        self.assertEqual(len(r), 10)
        self.assertFalse(r.truncated)

    def test_skipping_filtered_full_issue_limit_is_truncated(self):
        """本页有被 skip 的 PR 时，「本页不满 100」不能推出过滤后也到底了。"""
        def fake(url, token, *a, **k):
            if not url.endswith("page=1"):
                return [], {}
            return ([{"n": i, "is_pr": i < 20} for i in range(60)], {})
        ex.http_get = fake
        r = ex.paginate_skipping("https://api.github.com/x", "t", 40, "t",
                                 skip=lambda it: it["is_pr"])
        self.assertEqual(len(r), 40)
        self.assertTrue(r.truncated, "页内被 skip 的 PR 占名额，撞满上限必须标截断")

    def test_rewrap_carries_truncation_flags(self):
        """过滤一次不能把截断标记过滤掉（issues 那段就是这么丢的）。"""
        self._fake_pages()
        r = ex.paginate("https://api.github.com/x", "t", 150, "t")
        again = ex.rewrap_paginated([it for it in r if it["n"] % 2 == 0], r)
        self.assertIsInstance(again, ex.Paginated)
        self.assertTrue(again.truncated)
        self.assertEqual(len(again), 75)

    def test_rewrap_keeps_plain_list_usable(self):
        """来源没有标记时（普通 list）也不能炸，按未截断处理。"""
        again = ex.rewrap_paginated([1, 2, 3], [1, 2, 3])
        self.assertIsInstance(again, ex.Paginated)
        self.assertFalse(again.truncated)
        self.assertFalse(again.capped)
        self.assertEqual(again, [1, 2, 3])

    def test_issues_filter_goes_through_rewrap(self):
        """`export()` 里对 raw_issues_all 的防御性过滤**必须**保留 Paginated。

        这是 `meta["paginate_truncated"]["issues"]` 恒为 False 的根因：
        列表推导把它降级成普通 list，`getattr(..., "truncated", False)` 就永远
        取到默认值。`export()` 本身要联网，这里用源码切片钉住写法。
        """
        src = Path(ex.__file__).read_text(encoding="utf-8")
        tail = src.split("raw_issues_all = paginate_skipping(", 1)[1]
        head = tail.split("progress(\"Issues\", 0", 1)[0]
        self.assertIn("rewrap_paginated(", head,
                      "issues 过滤后必须用 rewrap_paginated 搬运截断标记")
        self.assertNotIn("raw_issues_all = [", head,
                         "直接列表推导会丢掉 truncated 标记")


class PrStatsBackfillTest(unittest.TestCase):
    """P0-3：PR 统计量必须能从已抓到的 files[] 求和，而不是恒 0。"""

    def _pr(self, **kw):
        return ex.map_pr({"number": 1, **kw})

    def test_map_pr_writes_none_not_zero(self):
        pr = self._pr()
        for k in ("additions", "deletions", "changed_files", "commits", "comments"):
            self.assertIsNone(pr[k], f"{k} 应为 None（未知），不能编成 0")

    def test_backfill_sums_files(self):
        entry = self._pr()
        entry["files_fetched"] = True
        entry["files"] = [
            {"additions": 10, "deletions": 2},
            {"additions": 5, "deletions": 3},
        ]
        entry = ex.backfill_pr_stats(entry)
        self.assertEqual(entry["changed_files"], 2)
        self.assertEqual(entry["additions"], 15)
        self.assertEqual(entry["deletions"], 5)

    def test_backfill_without_files_keeps_none(self):
        entry = self._pr()
        entry = ex.backfill_pr_stats(entry)
        self.assertIsNone(entry["additions"], "没抓到 files 时不许写 0")
        self.assertIsNone(entry["changed_files"])

    def test_backfill_counts_commits(self):
        entry = self._pr()
        entry["pr_commits_fetched"] = True
        entry["commits_list"] = [{"sha": "a"}, {"sha": "b"}]
        entry = ex.backfill_pr_stats(entry)
        self.assertEqual(entry["commits"], 2)

    def test_backfill_returns_new_dict_without_mutating_input(self):
        """复用路径传进来的 old 是 prev_prs 缓存对象，不能被原地改。"""
        entry = self._pr()
        entry["files_fetched"] = True
        entry["files"] = [{"additions": 1, "deletions": 2}]
        out = ex.backfill_pr_stats(entry)
        self.assertIsNot(out, entry)
        self.assertEqual(out["additions"], 1)
        self.assertIsNone(entry["additions"], "不得污染读盘缓存对象")

    def test_backfill_changed_files_ignores_non_dict_entries(self):
        """changed_files 与求和同口径：只计 dict 项。"""
        entry = self._pr()
        entry["files_fetched"] = True
        entry["files"] = [{"additions": 3, "deletions": 1}, "dirty"]
        out = ex.backfill_pr_stats(entry)
        self.assertEqual(out["changed_files"], 1)
        self.assertEqual(out["additions"], 3)

    def test_old_package_without_marker_still_backfills(self):
        """老包没有 pr_commits_fetched，但 commits_list 非空，仍应回填。"""
        entry = self._pr()
        entry["commits_list"] = [{"sha": "a"}]
        entry = ex.backfill_pr_stats(entry)
        self.assertEqual(entry["commits"], 1)


class PrTruncationFlagsTest(unittest.TestCase):
    """PR 详情三处 paginate 撞上限时必须留痕（下界不能被当成精确值）。"""

    def _pages(self, n, truncated):
        return ex.Paginated([{} for _ in range(n)], truncated=truncated)

    def test_all_three_flags_from_paginated(self):
        f = ex.pr_truncation_flags(True, self._pages(300, True), True,
                                   self._pages(200, True), self._pages(100, True))
        self.assertEqual(f, {"files_truncated": True, "commits_truncated": True,
                             "comments_truncated": True})

    def test_exact_limit_without_more_is_not_truncated(self):
        """上游正好 200 条且没有下一页 → 不许报「200+」（把知道说成不知道）。"""
        f = ex.pr_truncation_flags(True, self._pages(300, False), True,
                                   self._pages(200, False), self._pages(100, False))
        self.assertEqual(f, {"files_truncated": False, "commits_truncated": False,
                             "comments_truncated": False})

    def test_not_fetched_is_not_truncated(self):
        """没抓过是「未知」，不是「截断」——标记不能替代成功标记。"""
        f = ex.pr_truncation_flags(False, None, False, None, None)
        self.assertEqual(f, {"files_truncated": False, "commits_truncated": False,
                             "comments_truncated": False})

    def test_plain_list_source_is_tolerated(self):
        """抓取失败时传进来的是 None，不能抛异常。"""
        f = ex.pr_truncation_flags(True, [1, 2], True, [1], [1])
        self.assertFalse(any(f.values()))


class IssueCommentsTruncatedTest(unittest.TestCase):
    """Issue 评论截断：分页标记与上游计数两手都看，PR 侧只看分页标记。"""

    def test_paginated_flag_alone_marks_truncated(self):
        raw = ex.Paginated([{} for _ in range(3)], truncated=True)
        self.assertTrue(ex.issue_comments_truncated(True, raw, 3, 3))

    def test_upstream_total_larger_than_local_marks_truncated(self):
        raw = ex.Paginated([{}, {}], truncated=False)
        self.assertTrue(ex.issue_comments_truncated(True, raw, 5, 2))

    def test_matching_counts_and_no_flag_is_not_truncated(self):
        raw = ex.Paginated([{}, {}], truncated=False)
        self.assertFalse(ex.issue_comments_truncated(True, raw, 2, 2))

    def test_not_fetched_is_never_truncated(self):
        raw = ex.Paginated([{}], truncated=True)
        self.assertFalse(ex.issue_comments_truncated(False, raw, 5, 1))


class ReleaseCompareReuseTest(unittest.TestCase):
    """release compare 的复用判据（#5：未知 head_sha 不许每轮重拉）。"""

    REL = {"tag_name": "v1.0.0", "published_at": "2026-01-01T00:00:00Z"}

    def _old(self, head_sha, published_at="2026-01-01T00:00:00Z"):
        return {"tag_name": "v1.0.0", "published_at": published_at,
                "compare": {"head_sha": head_sha, "commits": []}}

    def test_unknown_head_sha_reuses(self):
        """本轮拿不到 tag sha（tag 在 --max-tags 窗口外）→ 重拉也没用，复用。"""
        self.assertTrue(ex.release_compare_reuse_ok(self._old(None), self.REL, None, True))

    def test_matching_head_sha_reuses(self):
        self.assertTrue(ex.release_compare_reuse_ok(self._old("abc"), self.REL, "abc", True))

    def test_moved_tag_refetches(self):
        """tag 被强推移动到别的提交（published_at 一个字没变）→ 必须重拉。"""
        self.assertFalse(ex.release_compare_reuse_ok(self._old("abc"), self.REL, "def", True))

    def test_legacy_missing_head_sha_upgrades_once(self):
        """老包没有 head_sha、本轮拿到了 → 重拉一次补齐（信息量变好）。"""
        self.assertFalse(ex.release_compare_reuse_ok(self._old(None), self.REL, "abc", True))

    def test_published_at_changed_refetches(self):
        """Release 正文/时间变了 → 必须重拉 compare。"""
        self.assertFalse(ex.release_compare_reuse_ok(
            self._old("abc", published_at="2025-12-31T00:00:00Z"), self.REL, "abc", True))

    def test_no_previous_compare_refetches(self):
        self.assertFalse(ex.release_compare_reuse_ok(
            {"tag_name": "v1.0.0", "compare": None}, self.REL, "abc", True))

    def test_non_incremental_never_reuses(self):
        self.assertFalse(ex.release_compare_reuse_ok(self._old("abc"), self.REL, "abc", False))


class HasDiffTwoStatesTest(unittest.TestCase):
    """P0-5：has_diff 只表示「真抓到过 diff」，不表示「有 files 键」。"""

    RAW = {
        "sha": "abc",
        "commit": {"message": "m", "author": {"name": "n", "date": "d"}},
        "parents": [{"sha": "p"}],
    }

    def test_unknown_has_no_files_key(self):
        c = ex.map_commit(self.RAW)
        self.assertFalse(c["has_diff"])
        self.assertNotIn("files", c, "没查过 diff 时不许写 files 键")

    def test_fetched_empty_is_a_real_answer(self):
        c = ex.map_commit(self.RAW, [], fetched=True)
        self.assertTrue(c["has_diff"])
        self.assertEqual(c["files"], [])

    def test_fetched_with_files(self):
        c = ex.map_commit(self.RAW, [{"filename": "x"}], fetched=True)
        self.assertTrue(c["has_diff"])
        self.assertEqual(len(c["files"]), 1)

    def test_files_without_fetched_does_not_claim_has_diff(self):
        """两个事实独立：给了 files 不等于声明抓过（不替调用方编标记）。"""
        c = ex.map_commit(self.RAW, [{"filename": "x"}])
        self.assertFalse(c["has_diff"])
        self.assertEqual(len(c["files"]), 1)


class PrFilesDoneTest(unittest.TestCase):
    """P1-4：复用判据以 files 非空为准，增量可自愈。"""

    def test_empty_files_is_not_done(self):
        old = {"files_fetched": True, "files": []}
        self.assertFalse(ex.pr_files_done(old), "标记为真但 files 为空 → 必须重抓")

    def test_missing_files_key_is_not_done(self):
        self.assertFalse(ex.pr_files_done({"files_fetched": True}))

    def test_nonempty_files_is_done_even_without_marker(self):
        self.assertTrue(ex.pr_files_done({"files": [{"filename": "a"}]}))

    def test_none_is_not_done(self):
        self.assertFalse(ex.pr_files_done(None))

    def test_pr_reuse_ok_requires_files(self):
        pr = {"updated_at": "t"}
        old = {"updated_at": "t", "files_fetched": True, "files": [],
               "pr_comments_fetched": True,
               "pr_commits_fetched": True, "commits_list": [{"sha": "a"}]}
        self.assertFalse(ex.pr_reuse_ok(old, pr, True, False))
        old["files"] = [{"filename": "a"}]
        self.assertTrue(ex.pr_reuse_ok(old, pr, True, False))

    def test_pr_reuse_ok_requires_commits(self):
        """提交列表抓取失败的 PR 不许整条复用——否则永远空着且无提示。"""
        pr = {"updated_at": "t"}
        old = {"updated_at": "t", "files_fetched": True, "files": [{"filename": "a"}],
               "pr_comments_fetched": True, "pr_commits_fetched": False,
               "commits_list": []}
        self.assertFalse(ex.pr_reuse_ok(old, pr, True, False))
        old["pr_commits_fetched"] = True
        self.assertTrue(ex.pr_reuse_ok(old, pr, True, False))


class BinaryExtTest(unittest.TestCase):
    """P2：漏网的二进制扩展名会被当文本读成乱码塞进 contents。"""

    def test_data_and_model_extensions_are_binary(self):
        for name in ("a.parquet", "m.onnx", "w.safetensors", "d.sqlite3", "v.webm"):
            self.assertFalse(ex.is_textish(name), name)

    def test_text_files_stay_text(self):
        for name in ("LICENSE", "README.md", "a.py", "Makefile", "a.json"):
            self.assertTrue(ex.is_textish(name), name)

    def test_extension_match_is_case_insensitive(self):
        self.assertFalse(ex.is_textish("A.PARQUET"))

    def test_old_entries_are_kept(self):
        for name in ("a.png", "a.zip", "a.docx", "a.jar"):
            self.assertIn(Path(name).suffix, ex.BINARY_EXT)


class AssetIndexWarnTest(unittest.TestCase):
    """P2：索引读写失败不许静默（静默的后果是图片全部重下）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_missing_index_is_empty_dict(self):
        self.assertEqual(ex.load_asset_index(self.out), {})

    def test_corrupt_index_falls_back_to_empty(self):
        (self.out / "assets").mkdir(parents=True)
        (self.out / "assets" / ".index.json").write_text("{bad", encoding="utf-8")
        self.assertEqual(ex.load_asset_index(self.out), {})

    def test_non_object_index_falls_back_to_empty(self):
        (self.out / "assets").mkdir(parents=True)
        (self.out / "assets" / ".index.json").write_text("[1,2]", encoding="utf-8")
        self.assertEqual(ex.load_asset_index(self.out), {})

    def test_round_trip(self):
        self.assertTrue(ex.save_asset_index(self.out, {"a.png": "sha1"}))
        self.assertEqual(ex.load_asset_index(self.out), {"a.png": "sha1"})

    def test_save_returns_false_on_failure(self):
        """assets 是文件而不是目录 → 写盘失败，必须返回 False。"""
        (self.out / "assets").write_text("not a dir", encoding="utf-8")
        self.assertFalse(ex.save_asset_index(self.out, {"x": "y"}))


class GraphqlCommentPagingTest(unittest.TestCase):
    """P2：附件解析只取 100 条评论，第 101 条往后的附件永远 404。"""

    URL = "https://github.com/user-attachments/assets/aaa"

    def setUp(self):
        self._orig = ex.graphql_post
        self.queries = []
        self.addCleanup(self._restore)

    def _restore(self):
        ex.graphql_post = self._orig

    def _install(self, always_more):
        def fake(token, q, variables=None):
            self.queries.append(q)
            second = "after:" in q
            return {"data": {"repository": {"p1": {
                "bodyHTML": "",
                "comments": {
                    "pageInfo": {"hasNextPage": always_more or not second,
                                 "endCursor": "CUR"},
                    "nodes": [],
                },
            }}}}
        ex.graphql_post = fake

    def _run(self):
        return ex.resolve_attachment_aliases(
            "o/r", [{"number": 1, "body": f"![a]({self.URL})"}], [], [], "tok"
        )

    def test_second_page_is_requested_when_has_next(self):
        self._install(always_more=False)
        self._run()
        self.assertEqual(len(self.queries), 2)
        self.assertIn('after: "CUR"', self.queries[1])

    def test_no_second_page_when_exhausted(self):
        def fake(token, q, variables=None):
            self.queries.append(q)
            return {"data": {"repository": {"p1": {
                "bodyHTML": "",
                "comments": {"pageInfo": {"hasNextPage": False, "endCursor": "CUR"},
                             "nodes": []},
            }}}}
        ex.graphql_post = fake
        self._run()
        self.assertEqual(len(self.queries), 1)

    def test_paging_stops_at_two_pages(self):
        """上限保留（避免无限翻），但最多两页。"""
        self._install(always_more=True)
        self._run()
        self.assertEqual(len(self.queries), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
