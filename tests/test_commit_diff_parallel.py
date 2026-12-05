# -*- coding: utf-8 -*-
"""Commit diff 段的增量契约。

本文件曾把「串行定预算」和「该不该重建条目」各复刻了一遍（`_plan` /
`_make_exporter`），真实循环改了它们照样绿——假保证。PR③ 起一律调 `export.py`
里的真实函数：

- ``plan_commit_diffs``：窗口（新→旧）优先、历史（新→旧）拿剩余预算；
  预算归一化（None / 0 = 不限）只在这里实现
- ``build_commit_entry``：命中缓存原样返回旧对象；没抓到且缓存也没有时不带 files
- ``merge_history_commits`` / ``build_backfilled_entry``：历史按缓存原序合并，
  回补成功的换新对象、失败的保留旧对象（下轮重试）

另有一条端到端等价的回归（``_TwoRoundConvergenceTest``）：第一轮预算不足导致
窗口外条目缺 diff，第二轮必须补上——这正是 P1-1 的现场。
"""

import copy
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402

PAYLOAD = {"files": [{"filename": "f", "patch": "+x", "additions": 1,
                      "deletions": 0, "changes": 1, "status": "modified"}],
           "stats": {"total": 1, "additions": 1, "deletions": 0}}


def _raw(sha, date="2026-01-01T00:00:00Z"):
    """构造原始 API 形状（`map_commit()` 真正会读的字段都给全）。"""
    return {
        "sha": sha,
        "commit": {"message": f"subject {sha}",
                   "author": {"name": "a", "email": "a@x", "date": date}},
        "author": {"login": "a"},
        "committer": {"login": "a"},
        "parents": [{"sha": "p"}],
    }


def _mapped(sha, date="2026-01-01T00:00:00Z", **kw):
    """构造一条「上一轮导出落盘」的已映射条目。"""
    item = {"sha": sha, "message": f"subject {sha}", "author_date": date,
            "parents": ["p"]}
    item.update(kw)
    return item


class _PlanCommitDiffsTest(unittest.TestCase):
    """预算分配的唯一致命点：窗口与历史共用同一个预算。"""

    def test_budget_is_not_exceeded(self):
        raw = [_raw(f"s{i}") for i in range(50)]
        plan = ex.plan_commit_diffs(raw, {}, 10)
        self.assertEqual(plan["planned"], 10)
        self.assertEqual(sum(1 for _c, _o, need in plan["window"] if need), 10)

    def test_budget_zero_means_unlimited(self):
        """0（CLI 的「不限」）归一化成窗口+缓存总量，不是「一条都不抓」。"""
        raw = [_raw(f"s{i}") for i in range(5)]
        plan = ex.plan_commit_diffs(raw, {}, 0)
        self.assertEqual(plan["budget"], 5)
        self.assertEqual(plan["planned"], 5)

    def test_cached_entries_do_not_consume_budget(self):
        raw = [_raw(f"s{i}") for i in range(10)]
        prev = {f"s{i}": _mapped(f"s{i}", has_diff=True) for i in range(6)}
        plan = ex.plan_commit_diffs(raw, prev, 3, incremental=True)
        # 前 6 条命中缓存，后 4 条里只有 3 条拿到预算
        self.assertEqual(plan["planned"], 3)
        self.assertEqual(sum(1 for _c, _o, need in plan["window"] if need), 3)

    def test_duplicate_sha_skipped(self):
        raw = [_raw("a"), _raw("a"), _raw("b"), _raw("a")]
        plan = ex.plan_commit_diffs(raw, {}, 10)
        self.assertEqual(len(plan["window"]), 2)
        self.assertEqual(plan["planned"], 2)

    def test_window_order_preserved(self):
        raw = [_raw(f"s{i}") for i in range(8)]
        plan = ex.plan_commit_diffs(raw, {}, 10)
        self.assertEqual([c["sha"] for c, _o, _n in plan["window"]],
                         [f"s{i}" for i in range(8)])

    def test_skip_details_fetches_nothing(self):
        raw = [_raw(f"s{i}") for i in range(5)]
        plan = ex.plan_commit_diffs(raw, {}, 10, skip_details=True)
        self.assertEqual(plan["planned"], 0)
        self.assertEqual(plan["history"], [])

    def test_history_entries_consume_remaining_budget(self):
        """核心回归：窗口 1 条缺 + 缓存 2 条缺、预算 10 → 三条都要拉。

        PR③ 之前 `planned` 只会是 1，另外两条永远补不上。
        """
        raw = [_raw("n1")]
        prev = {"o1": _mapped("o1", "2026-01-01T00:00:00Z"),
                "o2": _mapped("o2", "2026-01-02T00:00:00Z")}
        plan = ex.plan_commit_diffs(raw, prev, 10, incremental=True)
        self.assertEqual(plan["planned"], 3)
        self.assertEqual([o["sha"] for o in plan["history"]], ["o2", "o1"])
        self.assertEqual(plan["total_need"], 3)

    def test_history_selected_newest_first(self):
        """预算不够时优先补最近的提交（与分支 diff 的口径一致）。"""
        prev = {
            "old1": _mapped("old1", "2026-01-01T00:00:00Z"),
            "old2": _mapped("old2", "2026-01-02T00:00:00Z"),
            "old3": _mapped("old3", "2026-01-03T00:00:00Z"),
        }
        plan = ex.plan_commit_diffs([], prev, 2, incremental=True)
        self.assertEqual([o["sha"] for o in plan["history"]], ["old3", "old2"])

    def test_history_skips_entries_with_diff_marker(self):
        prev = {
            "done": _mapped("done", has_diff=True),
            "empty_but_done": _mapped("empty_but_done", files=[],
                                      has_diff=True),
            "missing": _mapped("missing"),
        }
        plan = ex.plan_commit_diffs([], prev, 10, incremental=True)
        self.assertEqual([o["sha"] for o in plan["history"]], ["missing"])

    def test_full_mode_has_no_history(self):
        """--full 不继承历史，别偷偷回补。"""
        raw = [_raw("n1")]
        prev = {"o1": _mapped("o1"), "o2": _mapped("o2")}
        plan = ex.plan_commit_diffs(raw, prev, 10, incremental=False)
        self.assertEqual(plan["history"], [])
        self.assertEqual(plan["planned"], 1)

    def test_plan_does_not_mutate_inputs(self):
        raw = [_raw("a"), _raw("b")]
        prev = {"c": _mapped("c"), "d": _mapped("d", has_diff=True)}
        raw_before, prev_before = copy.deepcopy(raw), copy.deepcopy(prev)
        ex.plan_commit_diffs(raw, prev, 10, incremental=True)
        self.assertEqual(raw, raw_before)
        self.assertEqual(prev, prev_before)


class _MergeHistoryCommitsTest(unittest.TestCase):
    """历史合并：保序、去重、身份契约。"""

    def test_merge_preserves_cache_order_and_skips_window(self):
        prev = {"s1": _mapped("s1"), "s2": _mapped("s2"), "s3": _mapped("s3")}
        merged = ex.merge_history_commits(prev, {"s2"}, [], {})
        self.assertEqual([e["sha"] for e, _b in merged], ["s1", "s3"])
        self.assertIs(merged[0][0], prev["s1"])

    def test_merge_backfills_only_fetched_targets(self):
        prev = {"s1": _mapped("s1"), "s2": _mapped("s2")}
        merged = ex.merge_history_commits(
            prev, set(), [prev["s1"]], {"s1": PAYLOAD})
        self.assertTrue(merged[0][1])
        self.assertIsNot(merged[0][0], prev["s1"])
        self.assertFalse(merged[1][1])
        self.assertIs(merged[1][0], prev["s2"])

    def test_merge_returns_same_object_when_not_backfilled(self):
        """没预算 / 抓取失败 → 原样返回旧对象，下轮才会被重试。"""
        prev = {"s1": _mapped("s1")}
        merged = ex.merge_history_commits(prev, set(), [prev["s1"]], {})
        self.assertFalse(merged[0][1])
        self.assertIs(merged[0][0], prev["s1"])

    def test_backfilled_entry_carries_files_stats_has_diff(self):
        old = _mapped("s1")
        out = ex.build_backfilled_entry(old, PAYLOAD)
        self.assertEqual(len(out["files"]), 1)
        self.assertEqual(out["files"][0]["filename"], "f")
        self.assertEqual(out["stats"]["total"], 1)
        self.assertTrue(out["has_diff"])

    def test_backfilled_entry_does_not_mutate_old(self):
        old = _mapped("s1")
        ex.build_backfilled_entry(old, PAYLOAD)
        self.assertNotIn("files", old)
        self.assertNotIn("has_diff", old)


class _TwoRoundConvergenceTest(unittest.TestCase):
    """P1-1 的端到端等价复现：窗口外的 commit 必须在后续轮次被补齐。

    第 1 轮预算 1（窗口 3 条）→ 只有最新一条有 diff；
    第 2 轮窗口只回 1 条新提交、预算 10 → 剩下 2 条历史必须补上。
    改前第 2 轮 planned == 1，这两条永远没有 files（fullcheck 反复报错）。
    """

    def _round(self, raw, prev, budget):
        plan = ex.plan_commit_diffs(raw, prev, budget, incremental=True)
        fetched = {}
        for c, _old, need in plan["window"]:
            if need:
                fetched[c["sha"]] = PAYLOAD
        for old in plan["history"]:
            fetched[old["sha"]] = PAYLOAD
        commits = [
            ex.build_commit_entry(c, old, fetched.get(c["sha"]), need,
                                  skip_details=False)
            for c, old, need in plan["window"]
        ]
        merged = ex.merge_history_commits(
            prev, {c["sha"] for c in raw}, plan["history"], fetched)
        commits.extend(entry for entry, _b in merged)
        return plan, commits

    def test_second_round_backfills_out_of_window_commits(self):
        raw1 = [_raw("c3"), _raw("c2"), _raw("c1")]   # 新→旧
        plan1, commits1 = self._round(raw1, {}, budget=1)
        self.assertEqual(plan1["planned"], 1)
        self.assertEqual([c["sha"] for c in commits1 if not c.get("has_diff")],
                         ["c2", "c1"])

        raw2 = [_raw("c4")]
        prev2 = {c["sha"]: c for c in commits1}
        plan2, commits2 = self._round(raw2, prev2, budget=10)
        self.assertEqual(plan2["planned"], 3)                       # 1 新 + 2 历史
        self.assertEqual([c["sha"] for c in commits2], ["c4", "c3", "c2", "c1"])
        self.assertTrue(all(c.get("has_diff") for c in commits2))
        self.assertEqual(len({c["sha"] for c in commits2}), len(commits2))


class _OrderAfterFetchTest(unittest.TestCase):
    """「并行抓取 → 串行按原序组装」必须保持顺序。"""

    def test_fetch_results_assembled_in_window_order(self):
        ex.reset_cancel()
        orig = ex.PARALLEL_WORKERS
        orig_gate = ex._GATE
        ex.PARALLEL_WORKERS = 4
        ex._GATE = ex._RateGate(1000.0)
        try:
            shas = [f"s{i}" for i in range(12)]
            # 让前面的慢、后面的快：完成顺序必然与输入顺序不同
            delays = {i: (len(shas) - i) * 0.008 for i in range(len(shas))}

            def fake_fetch(sha):
                time.sleep(delays[shas.index(sha)])
                return sha, {"sha": sha, "files": [], "stats": {}}

            fetched = {}
            ex.parallel_map(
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

    重建会走 `map_commit()`，而它把 `files` 默认成 `[]`，于是「有 diff 但文件
    列表恰好为空」的条目会被改写成「没抓过」，下一轮又去重拉一次。
    """

    def test_cached_entry_returns_same_object(self):
        old = _mapped("abc", has_diff=True, files=[])
        out = ex.build_commit_entry(_raw("abc"), old, None, needs_fetch=False)
        self.assertIs(out, old, "命中缓存必须原样返回旧对象，不能重建")

    def test_entry_with_empty_files_but_has_diff_is_not_refetched(self):
        """`has_diff=True` 但 `files=[]` 是「抓到了、确实没有文件」，不是「没抓过」。"""
        old = _mapped("abc", has_diff=True, files=[])
        out = ex.build_commit_entry(_raw("abc"), old, None, needs_fetch=False)
        self.assertIs(out, old)
        self.assertEqual(out["files"], [])

    def test_entry_without_diff_marker_is_rebuilt(self):
        """既无 has_diff 又无 files → 上轮没真抓到，必须重建（下轮重试）。"""
        out = ex.build_commit_entry(_raw("abc"), {"sha": "abc"}, None,
                                    needs_fetch=False)
        self.assertNotIn("files", out)
        self.assertFalse(out.get("has_diff"))
        self.assertEqual(out["sha"], "abc")

    def test_fetched_entry_is_rebuilt(self):
        """本轮真抓到了 → 必须重建以带上新数据。"""
        old = {"sha": "abc"}
        out = ex.build_commit_entry(_raw("abc"), old, PAYLOAD,
                                    needs_fetch=True)
        self.assertEqual(len(out["files"]), 1)
        self.assertTrue(out["has_diff"])


if __name__ == "__main__":
    unittest.main()
