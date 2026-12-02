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


def _sha(n: int) -> str:
    """稳定的 40 位假 sha。"""
    return f"{n:040x}"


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



if __name__ == "__main__":
    unittest.main()
