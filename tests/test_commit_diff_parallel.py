# -*- coding: utf-8 -*-
"""Commit diff 段并发化后的两条不变量。

改成并发时最容易出两个错，而且都不报错：

1. **`diff_budget` 超发**。原实现是 `if n_c_fetch < budget: ... n_c_fetch += 1`，
   串行时安全；并发时多个 worker 同时读到旧值，预算会被突破，
   一次导出多拉几十条 diff（浪费配额，用户无感知）。
2. **`commits` 顺序乱**。按完成顺序 append 会让 `commits.js` 与改前不同，
   「与改前逐字节比对」这条验收手段失效。

现在的做法是「串行定预算 → 并行抓取 → 串行按原序组装」。
下面用假的 http_get 验证这两条。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402


class _BudgetPlannerTest(unittest.TestCase):
    """把「串行定预算」这段逻辑单独测。

    真实循环在 `export()` 里、依赖 args / repo / token，直接跑整轮要联网。
    这里复刻那段判据，确保「预算消耗是在并发生效之前完成的」这个前提成立。
    """

    def _plan(self, shas, prev_commits, diff_budget, skip_details=False,
              incremental=False, needs_diff=None):
        need = needs_diff or (lambda old: old is None)

        def commit_needs_diff(old):
            return need(old)

        seen2 = set()
        window = []
        planned = 0
        for c in shas:
            sha = c.get("sha")
            if not sha or sha in seen2:
                continue
            seen2.add(sha)
            old = prev_commits.get(sha) if incremental else None
            if old is not None and not commit_needs_diff(old):
                window.append((c, old, False))
                continue
            if (not skip_details) and sha and planned < diff_budget:
                planned += 1
                window.append((c, old, True))
            else:
                window.append((c, old, False))
        return window, planned

    def test_budget_is_not_exceeded(self):
        shas = [{"sha": f"s{i}"} for i in range(50)]
        window, planned = self._plan(shas, {}, diff_budget=10)
        self.assertEqual(planned, 10)
        self.assertEqual(sum(1 for _c, _o, need in window if need), 10)

    def test_budget_zero_means_no_fetch(self):
        """diff_budget=0（--max-branch-diffs 0 或超出预算）时一条都不抓。"""
        shas = [{"sha": f"s{i}"} for i in range(5)]
        window, planned = self._plan(shas, {}, diff_budget=0)
        self.assertEqual(planned, 0)
        self.assertFalse(any(need for _c, _o, need in window))

    def test_cached_entries_do_not_consume_budget(self):
        """命中缓存的不消耗预算——这是既有契约。"""
        shas = [{"sha": f"s{i}"} for i in range(10)]
        prev = {f"s{i}": {"has_diff": True} for i in range(6)}
        window, planned = self._plan(
            shas, prev, diff_budget=3, incremental=True,
            needs_diff=lambda old: not (old and old.get("has_diff")),
        )
        # 前 6 条命中缓存，后 4 条里只有 3 条拿到预算
        self.assertEqual(planned, 3)
        need_count = sum(1 for _c, _o, need in window if need)
        self.assertEqual(need_count, 3)

    def test_duplicate_sha_skipped(self):
        """重复 sha 只算一次——否则预算被同一提交吃掉。"""
        shas = [{"sha": "a"}, {"sha": "a"}, {"sha": "b"}, {"sha": "a"}]
        window, planned = self._plan(shas, {}, diff_budget=10)
        self.assertEqual(len(window), 2)
        self.assertEqual(planned, 2)

    def test_window_order_preserved(self):
        """window 的顺序必须与 raw_commits 一致（新→旧）。"""
        shas = [{"sha": f"s{i}"} for i in range(8)]
        window, _ = self._plan(shas, {}, diff_budget=10)
        self.assertEqual([c["sha"] for c, _o, _n in window],
                         [f"s{i}" for i in range(8)])

    def test_skip_details_fetches_nothing(self):
        shas = [{"sha": f"s{i}"} for i in range(5)]
        _, planned = self._plan(shas, {}, diff_budget=10, skip_details=True)
        self.assertEqual(planned, 0)


class _OrderAfterFetchTest(unittest.TestCase):
    """「并行抓取 → 串行按原序组装」必须保持顺序。"""

    def test_fetch_results_assembled_in_window_order(self):
        ex.reset_cancel()
        orig = ex.PARALLEL_WORKERS
        orig_gate = ex._GATE
        ex.PARALLEL_WORKERS = 4
        ex._GATE = ex._RateGate(1000.0)
        try:
            import time
            shas = [f"s{i}" for i in range(12)]
            # 让前面的慢、后面的快：完成顺序必然与输入顺序不同
            delays = {i: (len(shas) - i) * 0.008 for i in range(len(shas))}

            def fake_fetch(sha):
                time.sleep(delays[shas.index(sha)])
                return sha, {"sha": sha, "files": [], "stats": {}}

            fetched = {}
            results = ex.parallel_map(
                lambda sha: fake_fetch(sha), shas,
                on_done=lambda i, item, r: fetched.__setitem__(r[0], r[1])
                if r else None,
            )
            # 串行组装：按 window 原顺序
            assembled = [fetched.get(sha) for sha in shas]
            self.assertEqual([a["sha"] for a in assembled], shas,
                             "组装结果必须与原始顺序一致")
        finally:
            ex.PARALLEL_WORKERS = orig
            ex._GATE = orig_gate
            ex.reset_cancel()

    def test_failed_fetch_leaves_sha_absent(self):
        """抓取失败的 sha 不该出现在结果里——调用方据此走「无 files 键」分支。"""
        ex.reset_cancel()
        orig = ex.PARALLEL_WORKERS
        orig_gate = ex._GATE
        ex.PARALLEL_WORKERS = 3
        ex._GATE = ex._RateGate(1000.0)
        try:
            def fake_fetch(sha):
                if sha == "bad":
                    raise RuntimeError("boom")
                return sha, {"sha": sha}

            fetched = {}
            ex.parallel_map(
                fake_fetch, ["a", "bad", "c"],
                on_done=lambda i, item, r: fetched.__setitem__(r[0], r[1])
                if r else None,
            )
            self.assertIn("a", fetched)
            self.assertIn("c", fetched)
            self.assertNotIn("bad", fetched)
        finally:
            ex.PARALLEL_WORKERS = orig
            ex._GATE = orig_gate
            ex.reset_cancel()


class _CachedEntryIdentityTest(unittest.TestCase):
    """命中缓存的条目必须**原样返回旧对象**，不能重建。

    这条容易在并发改造里丢掉：重建会走 `map_commit()`，而它把 `files` 默认成
    `[]`，于是「有 diff 但文件列表恰好为空」的条目会被改写成「没抓过」，
    下一轮又去重拉一次——静默的配额浪费。
    """

    def _make_exporter(self):
        """把 export() 里那段 build_entry 的判据复刻出来。

        直接调 export() 要联网，这里只测「该不该重建」这一个判断。
        """
        def commit_needs_diff(old):
            return not (old and (old.get("has_diff") or old.get("files")))

        def has_diff_done(old):
            return bool(old and (old.get("has_diff") or old.get("files")))

        def build_entry(c, old, fetched_payload, needs_fetch):
            if not needs_fetch and old is not None and not commit_needs_diff(old):
                return old
            return {"sha": c.get("sha"), "rebuilt": True,
                    "files": (fetched_payload or {}).get("files") or []}

        return build_entry

    def test_cached_entry_returns_same_object(self):
        build_entry = self._make_exporter()
        old = {"sha": "abc", "has_diff": True, "files": []}
        out = build_entry({"sha": "abc"}, old, None, needs_fetch=False)
        self.assertIs(out, old, "命中缓存必须原样返回旧对象，不能重建")

    def test_entry_with_empty_files_but_has_diff_is_not_refetched(self):
        """`has_diff=True` 但 `files=[]` 是「抓到了、确实没有文件」，不是「没抓过」。"""
        build_entry = self._make_exporter()
        old = {"sha": "abc", "has_diff": True, "files": []}
        out = build_entry({"sha": "abc"}, old, None, needs_fetch=False)
        self.assertIn("files", out)
        self.assertEqual(out["files"], [])

    def test_entry_without_diff_marker_is_rebuilt(self):
        """既无 has_diff 又无 files → 上轮没真抓到，必须重建（下轮重试）。"""
        build_entry = self._make_exporter()
        old = {"sha": "abc"}
        out = build_entry({"sha": "abc"}, old, None, needs_fetch=False)
        self.assertTrue(out.get("rebuilt"))

    def test_fetched_entry_is_rebuilt(self):
        """本轮真抓到了 → 必须重建以带上新数据。"""
        build_entry = self._make_exporter()
        old = {"sha": "abc", "has_diff": True, "files": []}
        out = build_entry({"sha": "abc"}, old, {"files": [{"filename": "x"}]},
                          needs_fetch=True)
        self.assertTrue(out.get("rebuilt"))
        self.assertEqual(len(out["files"]), 1)


if __name__ == "__main__":
    unittest.main()
