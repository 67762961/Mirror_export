"""导出侧增量复用判据的回归用例。

为什么单独开一个文件：本 PR 修的两个缺陷能长期潜伏，**直接原因是导出侧的
复用判据零测试覆盖** —— 判据写在 `export()` 的循环体里，想测就得跑整轮导出
（要联网、要真仓库），于是从来没人测。现在判据抽成了模块级纯函数
（`export.comment_reuse_ok` / `pr_reuse_ok` / `issue_reuse_ok`），
这里逐条钉住它们，不联网、不写盘。

两个必须分开的标记键（改这里前先读完 `comment_reuse_ok` 的 docstring）：

- Issue 用 `comments_fetched`：`/issues` 列表项**带** comments 字段，
  「上游说 0 条」是可靠信息，历史上据此写 True 是对的。
- PR 用 `pr_comments_fetched`：`/pulls` 列表项**没有** comments 字段，
  旧实现 `if comments > 0` 恒假 → 写死 True，本机 99 个 PR 里 93 个是假 true。
  键名相同就永远命中复用，改判据也救不了，**所以 PR 必须换键**。

如果有人图省事把两个键合回一个，`test_legacy_pr_marker_must_not_enable_reuse`
会立刻红。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402

OLD_TS = "2026-11-01T00:00:00Z"


class CommentReuseOkTest(unittest.TestCase):
    """单条评论的「已确认」判定。"""

    def test_issue_marker_confirms(self):
        self.assertTrue(ex.comment_reuse_ok("issue", {"comments_fetched": True}))

    def test_issue_nonempty_array_confirms_old_package(self):
        # 标记引入之前的老包：有非空评论数组同样算抓到了
        self.assertTrue(ex.comment_reuse_ok(
            "issue", {"issue_comments": [{"body": "hi"}]}))

    def test_issue_without_marker_and_without_body_is_not_confirmed(self):
        # 关键回归：这正是那个死循环的入口。老包无评论条目没有标记，
        # 必须判「未确认」→ 本轮重拉一次 → 写回标记 → 收敛。
        self.assertFalse(ex.comment_reuse_ok(
            "issue", {"comments": 0, "issue_comments": []}))

    def test_upstream_zero_count_is_not_a_reason_to_skip(self):
        # 判据只吃 old 条目，不吃上游计数 —— 旧实现那条逃生口已删除，
        # 这里用签名本身钉死：函数签名里根本没有「上游 comments」这个入参。
        import inspect
        params = list(inspect.signature(ex.comment_reuse_ok).parameters)
        self.assertEqual(params, ["kind", "old"])

    def test_pr_marker_confirms(self):
        self.assertTrue(ex.comment_reuse_ok("pr", {"pr_comments_fetched": True}))

    def test_legacy_pr_marker_must_not_enable_reuse(self):
        """旧包的 comments_fetched=True 在 PR 上是假标记，绝不能用来复用。"""
        self.assertFalse(ex.comment_reuse_ok(
            "pr", {"comments_fetched": True, "issue_comments": []}))

    def test_pr_without_any_marker_is_not_confirmed(self):
        self.assertFalse(ex.comment_reuse_ok("pr", {"comments": 0}))

    def test_non_dict_is_not_confirmed(self):
        self.assertFalse(ex.comment_reuse_ok("pr", None))
        self.assertFalse(ex.comment_reuse_ok("issue", None))


class PrReuseOkTest(unittest.TestCase):
    """整条 PR 的复用判定。"""

    def _old(self, **over):
        base = {
            "number": 5,
            "updated_at": OLD_TS,
            "files_fetched": True,
            "files": [{"filename": "a.py"}],
            "pr_comments_fetched": True,
            "pr_commits_fetched": True,
            "commits_list": [{"sha": "a"}],
            "issue_comments": [],
        }
        base.update(over)
        return base

    def test_full_hit_reuses(self):
        self.assertTrue(ex.pr_reuse_ok(self._old(), {"updated_at": OLD_TS},
                                       incremental=True, skip_details=False))

    def test_updated_at_changed_refetches(self):
        self.assertFalse(ex.pr_reuse_ok(self._old(), {"updated_at": "2026-12-01T00:00:00Z"},
                                        incremental=True, skip_details=False))

    def test_missing_comment_marker_refetches(self):
        old = self._old()
        old.pop("pr_comments_fetched")
        self.assertFalse(ex.pr_reuse_ok(old, {"updated_at": OLD_TS},
                                        incremental=True, skip_details=False))

    def test_legacy_fake_marker_does_not_reuse(self):
        """旧包 PR 带假 comments_fetched=True：必须判重拉。"""
        old = self._old(comments_fetched=True)
        old.pop("pr_comments_fetched")
        self.assertFalse(ex.pr_reuse_ok(old, {"updated_at": OLD_TS},
                                        incremental=True, skip_details=False))

    def test_missing_files_refetches(self):
        old = self._old(files_fetched=False, files=[])
        self.assertFalse(ex.pr_reuse_ok(old, {"updated_at": OLD_TS},
                                        incremental=True, skip_details=False))

    def test_skip_details_never_reuses(self):
        # --skip-details 本轮有意不抓详情，复用会掩盖「本轮没抓」这个事实
        self.assertFalse(ex.pr_reuse_ok(self._old(), {"updated_at": OLD_TS},
                                        incremental=True, skip_details=True))

    def test_non_incremental_never_reuses(self):
        self.assertFalse(ex.pr_reuse_ok(self._old(), {"updated_at": OLD_TS},
                                        incremental=False, skip_details=False))

    def test_no_previous_entry_refetches(self):
        self.assertFalse(ex.pr_reuse_ok(None, {"updated_at": OLD_TS},
                                        incremental=True, skip_details=False))

    def test_missing_commit_marker_with_empty_list_refetches(self):
        """老包没有 pr_commits_fetched 且 commits_list 为空 → 判重拉。"""
        old = self._old(commits_list=[])
        old.pop("pr_commits_fetched")
        self.assertFalse(ex.pr_reuse_ok(old, {"updated_at": OLD_TS},
                                        incremental=True, skip_details=False))

    def test_legacy_nonempty_commits_list_still_reuses(self):
        """老包没标记但 commits_list 非空：确凿证据，允许复用（不自愈成重拉）。"""
        old = self._old()
        old.pop("pr_commits_fetched")
        self.assertTrue(ex.pr_reuse_ok(old, {"updated_at": OLD_TS},
                                       incremental=True, skip_details=False))

    def test_marker_true_with_zero_commits_reuses(self):
        """PR 确实只有 0 条提交（标记 True）→ 不许每轮重拉。"""
        old = self._old(pr_commits_fetched=True, commits_list=[])
        self.assertTrue(ex.pr_reuse_ok(old, {"updated_at": OLD_TS},
                                       incremental=True, skip_details=False))


class IssueReuseOkTest(unittest.TestCase):
    """整条 Issue 的复用判定。"""

    def _old(self, **over):
        base = {
            "number": 44,
            "updated_at": OLD_TS,
            "comments_fetched": True,
            "issue_comments": [],
        }
        base.update(over)
        return base

    def test_full_hit_reuses(self):
        self.assertTrue(ex.issue_reuse_ok(self._old(), {"updated_at": OLD_TS},
                                          incremental=True, skip_details=False))

    def test_without_marker_refetches(self):
        """老包无标记的无评论 Issue：重拉一次，把标记补上（自愈）。"""
        old = self._old()
        old.pop("comments_fetched")
        self.assertFalse(ex.issue_reuse_ok(old, {"updated_at": OLD_TS},
                                           incremental=True, skip_details=False))

    def test_updated_at_changed_refetches(self):
        self.assertFalse(ex.issue_reuse_ok(self._old(), {"updated_at": "2026-12-01T00:00:00Z"},
                                           incremental=True, skip_details=False))

    def test_skip_details_never_reuses(self):
        self.assertFalse(ex.issue_reuse_ok(self._old(), {"updated_at": OLD_TS},
                                           incremental=True, skip_details=True))


class KeySeparationTest(unittest.TestCase):
    """两个键各管一边，不许合并 —— 这是本 PR 最容易踩回来的一处。"""

    def test_issue_and_pr_use_different_keys(self):
        issue_old = {"comments_fetched": True}
        self.assertTrue(ex.comment_reuse_ok("issue", issue_old))
        # 同一个条目当 PR 看就不成立：PR 不认旧键
        self.assertFalse(ex.comment_reuse_ok("pr", issue_old))

    def test_pr_key_does_not_confirm_issue(self):
        # 反向也必须是隔离的，否则只是把串味换了个方向
        self.assertFalse(ex.comment_reuse_ok("issue", {"pr_comments_fetched": True}))


if __name__ == "__main__":
    unittest.main()
