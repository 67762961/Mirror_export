"""界面侧单测：日志分级判定（gui_core.classify_log_line）。

直接用 Python 标准库 unittest 跑，不联网、不依赖 PyQt。
运行：PYTHONIOENCODING=utf-8 python -m unittest tests.test_log_levels -v

守的是 issue #28 修掉的契约：**级别只看行首语义标记，不按整行字面猜**。
曾经的实现用 `if "失败" in text: return LOG_ERROR` 兜底，于是
`正文图片: 新下 0, 复用 5, 失败/跳过 0` 这类统计行、以及 commit message /
PR 标题 / issue 标题里带「失败」二字的行全被标红；更糟的是红不红取决于
上游仓库的文案，用户既无法理解也无法规避。

用例分四组：
1. 误报组 —— 正文含「失败」但语义正常，必须不红（bug 本体）；
2. 真失败组 —— 各阶段单点失败必须仍然红，一个都不能漏（收紧规则的代价）；
3. 判序组 —— `[warn] … 失败` 是警告不是错误，标签不得互相劫持；
4. 边界组 —— 空行、纯空白、traceback 续行、缓存写盘失败等。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import gui_core as gc  # noqa: E402


class NoFalsePositiveTest(unittest.TestCase):
    """正文里出现「失败」二字但语义正常 —— 一律不得标红（issue #28）。"""

    def test_image_stat_line_is_not_error(self):
        # 零失败却被标红的典型行：统计口径里的「失败/跳过 0」
        line = "  正文图片: 新下 0, 复用 5, 失败/跳过 0, 映射 3"
        self.assertNotEqual(gc.classify_log_line(line), gc.LOG_ERROR)

    def test_commit_message_with_failure_word(self):
        # commit 首行带「失败」二字（issue 正文点名的场景）
        line = "  Commit diff [3/20 15%] · 1a2b3c4 修复失败重试逻辑"
        self.assertNotEqual(gc.classify_log_line(line), gc.LOG_ERROR)

    def test_pr_title_with_failure_word(self):
        line = "  PR [12/40 30%] · #41 补充失败场景的处理"
        self.assertNotEqual(gc.classify_log_line(line), gc.LOG_ERROR)

    def test_issue_title_with_failure_word(self):
        line = "  Issue [7/30 23%] · #28 日志输出框异常的把 [失败] 字样行标红"
        self.assertNotEqual(gc.classify_log_line(line), gc.LOG_ERROR)

    def test_branch_diff_stat_with_failure_word(self):
        line = "  分支 diff: main...dev 失败条目 0 / 成功 12"
        self.assertNotEqual(gc.classify_log_line(line), gc.LOG_ERROR)

    def test_plain_info_line(self):
        line = "  文件树: 128 个文件"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO)


class RealFailureStillRedTest(unittest.TestCase):
    """收紧规则不能把真失败一起放走 —— 它们是同一条消息的两个方向。"""

    def test_error_bracket_prefix(self):
        self.assertEqual(gc.classify_log_line("[错误] 导出中止（exit code 1）"), gc.LOG_ERROR)

    def test_failure_bracket_prefix(self):
        self.assertEqual(gc.classify_log_line("[失败] 图床上传不可用"), gc.LOG_ERROR)

    def test_fullwidth_colon_error(self):
        # 早期文案用全角冒号
        self.assertEqual(gc.classify_log_line("错误：未设置 GITHUB_TOKEN"), gc.LOG_ERROR)

    def test_halfwidth_colon_error(self):
        # export.py 参数校验失败走的是半角冒号，必须一并认
        self.assertEqual(gc.classify_log_line("错误: 未设置 GITHUB_TOKEN"), gc.LOG_ERROR)

    def test_export_failed_line(self):
        # export.py 的 CLI 入口：log(f"\n导出失败: {e}")
        self.assertEqual(gc.classify_log_line("\n导出失败: 请求超时"), gc.LOG_ERROR)

    def test_traceback_header(self):
        self.assertEqual(
            gc.classify_log_line("Traceback (most recent call last):"), gc.LOG_ERROR
        )

    def test_traceback_file_line(self):
        self.assertEqual(
            gc.classify_log_line('  File "export.py", line 2801, in main'), gc.LOG_ERROR
        )

    def test_traceback_bare_exception_line(self):
        self.assertEqual(gc.classify_log_line("ValueError: invalid literal"), gc.LOG_ERROR)

    def test_traceback_dotted_exception_line(self):
        self.assertEqual(
            gc.classify_log_line("urllib.error.HTTPError: 404"), gc.LOG_ERROR
        )

    def test_cache_save_failed_is_error(self):
        # 提示语承诺「已保存」却写盘失败，用户必须看见
        line = "[缓存] 组合「默认」保存失败：Permission denied"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_ERROR)


class OrderAndPrefixTest(unittest.TestCase):
    """`[warn]` 必须先于所有失败相关判定，否则警告会被误升级成错误。"""

    def test_warn_with_failure_word_is_warn(self):
        # 16 处 `[warn] … 失败: {e}` 属于「可继续的降级」，不是致命错误
        line = "[warn] commit 1a2b3c4 files 失败: 403"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_WARN)

    def test_warn_rate_limit(self):
        line = "[warn] PR: 已达 10000 条保护上限，停止翻页"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_WARN)

    def test_rate_limit_prefix(self):
        line = "  [rate-limit] 剩余 0，等待 60s 后重试"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_WARN)

    def test_warning_bracket_prefix(self):
        line = "[警告] 输出目录非空"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_WARN)

    def test_progress_note_failure_suffix_is_info(self):
        # 行为变更：进度行的 note 是上游可控文本，整行一律 info（实质信息在紧跟的 [warn] 行）
        line = "  文件内容 [7/20 35%] · data/a.md（失败）"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO)

    def test_progress_note_halfwidth_suffix_is_info(self):
        line = "  文件内容 [7/20 35%] · data/a.md(失败)"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO)


class CacheAndSuccessTest(unittest.TestCase):
    """缓存与成功提示不能被前面的规则吃掉。"""

    def test_cache_hint(self):
        line = "[缓存] 组合「默认」已保存 → token_cache.json"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_CACHE)

    def test_cache_no_profile(self):
        line = "[缓存] 当前未选组合，未保存；可点「另存为…」建一个"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_CACHE)

    def test_export_done(self):
        # 「导出完成」是界面 InfoBar 的标题，不进日志；真正的收尾行是 export.py 的结束语
        line = "完成。请将整个目录拷入内网，双击 index.html 打开。"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_SUCCESS)

    def test_profile_deleted(self):
        self.assertEqual(gc.classify_log_line("已删除组合「旧」"), gc.LOG_SUCCESS)


class EdgeCaseTest(unittest.TestCase):
    """空行与退化输入：不能抛异常，也不能误判成错误。"""

    def test_empty_line(self):
        self.assertEqual(gc.classify_log_line(""), gc.LOG_INFO)

    def test_blank_line(self):
        self.assertEqual(gc.classify_log_line("   \t  "), gc.LOG_INFO)

    def test_none_line(self):
        self.assertEqual(gc.classify_log_line(None), gc.LOG_INFO)

    def test_leading_whitespace_error_still_red(self):
        # 前缀判定前会 strip，缩进的错误行照样红
        self.assertEqual(gc.classify_log_line("    [错误] 连接超时"), gc.LOG_ERROR)

    def test_level_constants_are_distinct(self):
        # 五个级别不能撞值，否则配色表会互相覆盖
        levels = [gc.LOG_INFO, gc.LOG_CACHE, gc.LOG_SUCCESS, gc.LOG_WARN, gc.LOG_ERROR]
        self.assertEqual(len(set(levels)), len(levels))


if __name__ == "__main__":
    unittest.main()
