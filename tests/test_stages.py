"""界面侧单测：进度阶段表必须「可切换」，不能追加（issue #30 C1）。

直接用标准库 unittest 跑，不联网、不依赖 PyQt。
运行：PYTHONIOENCODING=utf-8 python -m unittest tests.test_stages -v

守的是一个**静默回归**：全量检查有自己的一套进度阶段（读取本地包 / 离线判定 /
远端总数 / …）。最自然的写法是 `STAGES.append(("远端总数", 4))`，但导出流程结束时
`_STAGE_DECLARED["max_idx"]` 已经走到导出表的末尾，而新追加的阶段从未被上报，
于是它会被 `skipped_names` 之外的 `live_weight` 收进分母 —— 导出最后一帧的
overall 从 100 掉到 98。日志一切正常，只有进度条永远差那一截。

用例分四组：
1. 基准组 —— 导出表跑完必须 100%；
2. 追加组 —— 复现「往同一张表里加阶段」导致的掉点（反面用例，锁住这个坑）；
3. 切换组 —— 检查表跑完也是 100%，且 stage_n 等于检查表长度；
4. 往返组 —— 检查之后紧接着导出，仍必须 100%（同一进程连续跑的实际情况）。
"""
import io
import json
import contextlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402

PROGRESS_TAG = "__PROGRESS__"


def _capture(fn):
    """跑 fn()，返回它写出的所有 `__PROGRESS__` 机器行（已解析）。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn()
    out = []
    for line in buf.getvalue().splitlines():
        if line.startswith(PROGRESS_TAG):
            out.append(json.loads(line[len(PROGRESS_TAG):]))
    return out


def _run_table(table):
    """按顺序把某张表的每个阶段各上报一次「跑满」，返回最后的机器行。"""
    def go():
        for name, _weight in table:
            ex.progress(name, 1, 1, "x")
    frames = _capture(go)
    return frames[-1] if frames else None


class StageTableBaselineTest(unittest.TestCase):
    """基准：导出表本身必须能跑到 100%。"""

    def test_export_table_reaches_100(self):
        ex.set_stage_table("export")
        last = _run_table(ex.STAGES)
        self.assertIsNotNone(last)
        self.assertEqual(last["overall"], 100)
        self.assertEqual(last["stage_n"], len(ex.STAGES))

    def test_unknown_table_name_is_rejected(self):
        # 拼错表名不能被静默吞掉：一旦吞掉，progress() 找不到阶段、进度条不动
        with self.assertRaises(ValueError):
            ex.set_stage_table("exports")

    def test_current_table_tracks_switches(self):
        ex.set_stage_table("check")
        self.assertEqual(ex._CURRENT_TABLE["kind"], "check")
        ex.set_stage_table("export")
        self.assertEqual(ex._CURRENT_TABLE["kind"], "export")


class AppendingStagesBreaksExportTest(unittest.TestCase):
    """反面用例：往导出表里 append 检查阶段会让导出掉到 98（issue #30 的坑）。

    注意这里**只上报导出原有的阶段名** —— 真实场景就是 append 之后 export()
    仍只会走它自己的 17 个阶段，新加的那个永远不会被上报，于是它进分母不进分子。
    如果按「把表里每个阶段都跑一遍」来写，反而会跑出 100%，测不出这个坑。
    """

    def test_appending_check_stages_drops_overall(self):
        original = list(ex.STAGES)
        try:
            ex.STAGES.append(("远端总数", 4))
            ex.set_stage_table("export")  # 让被改过的 STAGES 生效
            names = [n for n, _ in original]

            def go():
                for name in names:
                    ex.progress(name, 1, 1, "x")

            last = _capture(go)[-1]
            # 追加的阶段从未上报，却进了分母 —— overall 到不了 100
            self.assertLess(last["overall"], 100)
            self.assertEqual(last["overall"], 96)
        finally:
            ex.STAGES[:] = original
            ex.set_stage_table("export")

    def test_switching_table_produces_100(self):
        # 与上一个用例对照：同样的「跑一遍导出阶段」，但换成 set_stage_table 的
        # 两张表就仍是 100% —— 这正是本 PR 采用的方案
        ex.set_stage_table("export")
        self.assertEqual(_run_table(ex.STAGES)["overall"], 100)


class CheckTableTest(unittest.TestCase):
    """检查表：独立存在、跑完同样是 100%。"""

    def test_check_table_reaches_100(self):
        ex.set_stage_table("check")
        last = _run_table(ex.CHECK_STAGES)
        self.assertEqual(last["overall"], 100)
        self.assertEqual(last["stage_n"], len(ex.CHECK_STAGES))

    def test_check_stage_names_do_not_overlap_export(self):
        # 两张表的名字必须互不重叠：重叠意味着切表后旧阶段名仍能命中，
        # 会让「切错表」不报错，反而更难查
        export_names = {n for n, _ in ex.STAGES}
        check_names = {n for n, _ in ex.CHECK_STAGES}
        self.assertEqual(export_names & check_names, set())


class RoundTripTest(unittest.TestCase):
    """往返：检查之后紧接着导出（同一进程），导出必须仍能 100%。"""

    def test_export_after_check_still_reaches_100(self):
        ex.set_stage_table("check")
        _run_table(ex.CHECK_STAGES)
        ex.set_stage_table("export")
        last = _run_table(ex.STAGES)
        self.assertEqual(last["overall"], 100)

    def test_check_after_export_still_reaches_100(self):
        ex.set_stage_table("export")
        _run_table(ex.STAGES)
        ex.set_stage_table("check")
        last = _run_table(ex.CHECK_STAGES)
        self.assertEqual(last["overall"], 100)

    def test_set_stage_table_resets_round_state(self):
        # 单调保护与「已见阶段」都是单轮状态，切表必须一并清零，
        # 否则新一轮首帧会被上一轮的 100 顶住
        ex.set_stage_table("export")
        _run_table(ex.STAGES)
        # 索引写盘失败计数同样是单轮状态：上一轮失败过，不能记到下一轮的
        # meta.file_stats 上（GUI 同一进程内会连续导出多次）
        ex._INDEX_SAVE_FAILED["n"] = 3
        ex.set_stage_table("check")
        self.assertEqual(ex._LAST_OVERALL["value"], 0)
        self.assertEqual(ex._SEEN_STAGES, set())
        self.assertEqual(ex._STAGE_DECLARED["max_idx"], 0)
        self.assertEqual(ex._INDEX_SAVE_FAILED["n"], 0)


if __name__ == "__main__":
    unittest.main()
