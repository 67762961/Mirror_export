"""界面侧单测：日志分级判定（gui_core.classify_log_line）。

直接用 Python 标准库 unittest 跑，不联网、不依赖 PyQt。
运行：PYTHONIOENCODING=utf-8 python -m unittest tests.test_log_levels -v

守的是 issue #28 修掉的契约：**级别只看行首语义标记，不按整行字面猜**。
曾经的实现用 `if "失败" in text: return LOG_ERROR` 兜底，于是
`正文图片: 新下 0, 复用 5, 失败/跳过 0` 这类统计行、以及 commit message /
PR 标题 / issue 标题里带「失败」二字的行全被标红；更糟的是红不红取决于
上游仓库的文案，用户既无法理解也无法规避。

用例分五组：
1. 误报组 —— 正文含「失败」但语义正常，必须不红（bug 本体）；
2. 真失败组 —— 各阶段单点失败必须仍然红，一个都不能漏（收紧规则的代价）；
3. 判序组 —— `[warn] … 失败` 是警告不是错误，标签不得互相劫持；
4. 边界组 —— 空行、纯空白、traceback 续行、缓存写盘失败等；
5. 进度行组 / 组合名组 —— 这两处的文字是**上游/用户可控**的，
   任何「正文里出现某词」的判定都会被它们带跑（issue #28 的第二种表现）。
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


class ProgressLineTest(unittest.TestCase):
    """进度行一律 info —— 它的 note 里是**上游可控文本**，任何关键词规则都不许读。

    这是 issue #28 的第二种表现：截图里 `Commit diff [135/146 92%] · 63cd148
    fix:导出进行时将可选控件冻结 导出完成后恢复` 被标成成功绿，只因为 commit 首行
    恰好含「导出完成」。同一条进度行还会因为 note 含「失败」「[错误]」「Traceback」
    等字样被染成别的颜色 —— 级别完全由上游仓库的文案决定。
    """

    def test_commit_message_with_success_word_is_info(self):
        # 用户截图里的原始行
        line = ("  Commit diff [135/146 92%] · 63cd148 "
                "fix:导出进行时将可选控件冻结 导出完成后恢复")
        self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO)

    def test_progress_note_with_success_hint_is_info(self):
        for note in ("已保存组合后刷新下拉", "已删除组合时避免越界", "已新建组合后自动切换"):
            line = f"  Commit diff [3/146  2%] · a1b2c3d feat:{note}"
            self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO, note)

    def test_pr_title_with_success_word_is_info(self):
        line = "  PR 详情 [12/80 15%] · #41 修复导出完成的提示重复"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO)

    def test_progress_note_with_error_prefix_is_info(self):
        # note 里原样带着上游文案的「[错误]」，不因为它像前缀就变红
        line = "  Commit diff [6/146  4%] · d4e5f6a [错误] 修复配置读取"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO)

    def test_progress_note_with_traceback_word_is_info(self):
        line = "  Commit diff [8/146  5%] · f6a7b8c Traceback (most recent call last) 处理"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO)

    def test_progress_note_with_exception_line_is_info(self):
        line = "  Commit diff [9/146  6%] · a7b8c9d ValueError: 加个防御"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO)

    def test_progress_note_with_failure_suffix_is_info(self):
        # 上游标题本身以「（失败）」结尾时，也不能被当成进度 note 的失败标记
        line = "  Commit diff [10/146 6%] · b8c9dae 修复回滚（失败）"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO)

    def test_real_failure_note_is_info_not_warn(self):
        # 进度行的失败标记只是过程提示；真失败另有 `[warn] ... 失败: {e}` 行（见下条）
        line = "  文件内容 [7/20 35%] · data/a.md（失败）"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO)

    def test_progress_line_does_not_shadow_real_warn_line(self):
        # 文件读取失败的**实质信息**在紧跟的 [warn] 行里，那条必须仍是 warn
        line = "  [warn] 读取 data/a.md 失败: FileNotFoundError(2, ...)"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_WARN)

    def test_branch_note_is_info(self):
        line = "  分支对比 [2/9 22%] · dev（已包含于主干）"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO)

    def test_stage_transition_lines_are_info(self):
        for line in ("  拉取 tags ...", "  写出 data/*.js ...", "  无新 commit"):
            self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO, line)


class ProgressPatternTightnessTest(unittest.TestCase):
    """进度行正则按**结构**匹配，不能被正文内容伪造，也不能过宽吞掉别的行。"""

    def test_real_progress_shapes_match(self):
        # export.py:279 实际会产出的形状（注意分数用 2/3 位宽、百分比右对齐）
        lines = (
            "  仓库信息 [1/1 100%]",
            "  Commit diff [126/146  86%] · e4f7cc7 feat:xxx",
            "  文件内容 [7/20  35%] · data/a.md（失败）",
            "  分支 diff [0/0   0%]",
            "  写出数据 [9/9 100%] · files.js",
        )
        for line in lines:
            self.assertTrue(gc._PROGRESS_RE.match(line.strip()), line)
            self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO, line)

    def test_error_line_containing_bracket_is_not_progress(self):
        # 真实的错误行里带 `[1/2 50%]` 也不能被进度规则吞掉
        line = "[错误] 步骤 [1/2 50%] 失败"
        self.assertFalse(gc._PROGRESS_RE.match(line.strip()))
        self.assertEqual(gc.classify_log_line(line), gc.LOG_ERROR)

    def test_stat_line_is_not_progress(self):
        line = "  正文图片: 新下 0, 复用 5, 失败/跳过 0, 映射 3"
        self.assertFalse(gc._PROGRESS_RE.match(line.strip()))
        self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO)

    def test_long_text_before_marker_is_not_progress(self):
        # 阶段名是短的（最长「Tags/Releases」13 字符，正则上限 32）；
        # 长句后面跟 `[n/m p%]` 不是进度行
        line = ("  这条日志写得很长很长很长很长很长很长很长很长很长很长很长很长很长很长 [1/2 50%] 尾巴")
        self.assertFalse(gc._PROGRESS_RE.match(line.strip()))

    def test_cache_line_is_not_progress(self):
        line = "[缓存] 组合「默认」已保存 → gh_token_cache.json"
        self.assertFalse(gc._PROGRESS_RE.match(line.strip()))


class ProfileNameHijackTest(unittest.TestCase):
    """组合名是**用户可控**的，判定不得被名字里的字样带跑。"""

    NAMES = ("失败试验", "错误复现", "[错误]用例", "已保存的默认", "Traceback 复现")

    def test_cache_save_success_stays_cache(self):
        for n in self.NAMES:
            line = f"[缓存] 组合「{n}」已保存 → gh_token_cache.json"
            self.assertEqual(gc.classify_log_line(line), gc.LOG_CACHE, n)

    def test_cache_save_failure_stays_error(self):
        for n in self.NAMES:
            line = f"[缓存] 组合「{n}」保存失败：Permission denied"
            self.assertEqual(gc.classify_log_line(line), gc.LOG_ERROR, n)

    def test_profile_ops_stay_success(self):
        for n in self.NAMES:
            for line in (f"已保存组合「{n}」", f"已新建组合「{n}」", f"已删除组合「{n}」"):
                self.assertEqual(gc.classify_log_line(line), gc.LOG_SUCCESS, line)

    def test_rename_is_success(self):
        # 重命名的消息语序与其余相反：`组合「旧」已重命名为「新」`
        line = "组合「默认」已重命名为「新名」"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_SUCCESS)


class CacheAndSuccessTest(unittest.TestCase):
    """缓存与成功提示不能被前面的规则吃掉。"""

    def test_cache_hint(self):
        line = "[缓存] 组合「默认」已保存 → token_cache.json"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_CACHE)

    def test_cache_no_profile(self):
        line = "[缓存] 当前未选组合，未保存；可点「另存为…」建一个"
        self.assertEqual(gc.classify_log_line(line), gc.LOG_CACHE)

    def test_export_done_banner(self):
        # 导出真正结束的结束语（export.py 收尾那一行）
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


class CheckLineTest(unittest.TestCase):
    """全量检查的日志行（issue #30）：同样不许被关键词带跑。

    `fullcheck.render_text()` 的每一行都以 `[检查]` 开头，正文里是仓库名、
    文件路径、缺失 sha 这类**上游可控文本**。issue #28 的教训是：判定只许看
    行首固定标记，绝不能让正文里的字（「失败」「缺失」「不完整」）决定颜色。
    """

    def test_check_lines_are_info_even_with_alarming_words(self):
        lines = [
            "[检查] 仓库 67762961/Mirror_export",
            "[检查] PR  不完整  本地 10 / 远端 29 个  撞上限：--max-prs=10，少 19",
            "[检查] Issue 评论  不完整  本地 2 个  2 个 Issue 的评论没抓到",
            "[检查] 文件  不完整  本地 28 项  远端有 3 个文件本地没有",
            "[检查] 结论：不完整 —— Commit、PR 需要再导出一轮才能补齐",
            "[检查] 结论：完整 —— 本地已覆盖远端当前状态",
            "[检查] 结论：无法判断 —— 有项目拿不到远端总数，试试联网重查",
            "[检查]    ↳ 把该上限调到 29（或 0=全部）再导一次",
        ]
        for line in lines:
            self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO, line)

    def test_check_line_with_repo_named_failure_is_still_info(self):
        # 仓库名里带「失败」二字（用户可控），不能让整行变红
        self.assertEqual(
            gc.classify_log_line("[检查] 仓库 someone/失败试验"), gc.LOG_INFO)

    def test_check_warn_lines_are_warn(self):
        # [warn] 排在 [检查] 之前，检查里的降级提示必须仍是黄色而不是 info
        for line in (
            "[warn] 检查: 取远端文件树失败: timeout",
            "[warn] 检查: REST 探测 prs 总数失败: down",
            "[warn] 检查: GraphQL 取远端总数失败（改用 REST 兜底）: 403",
        ):
            self.assertEqual(gc.classify_log_line(line), gc.LOG_WARN, line)

    def test_check_failure_line_is_error(self):
        self.assertEqual(
            gc.classify_log_line("[错误] 检查中止（exit code 1），详见上方日志"),
            gc.LOG_ERROR)

    def test_check_prefixed_fatal_error_is_still_error(self):
        # 检查侧的致命错误也带 `[检查]` 前缀（AGENTS：检查日志行行首要有固定标记），
        # 但它是错误、不是普通进度行 —— 补前缀不能把红色降成蓝色。
        # 判级只看 `[检查]` 之后紧跟的那个行首标记，不读正文，issue #28 不会重演。
        for line in (
            "[检查] 错误: 输出目录里没有 data/ 缓存，不是一个导出包: D:/x",
            "[检查] 错误: 联网检查需要 GITHUB_TOKEN（或改用 --check-offline 只查本地）",
            "[检查] 错误: 包里没有记录仓库名（meta.repo），无法联网比对",
            "[检查] 错误：半角冒号同样算",
        ):
            self.assertEqual(gc.classify_log_line(line), gc.LOG_ERROR, line)

    def test_check_prefix_with_alarming_body_stays_info(self):
        # 反面用例：正文里出现「错误」「失败」字样、但行首标记不是错误前缀时仍是 info
        for line in (
            "[检查] 仓库 someone/错误试验",
            "[检查] 结论：不完整 —— 导出失败过的条目已重试",
        ):
            self.assertEqual(gc.classify_log_line(line), gc.LOG_INFO, line)

    def test_progress_lines_from_check_mode_are_info(self):
        # 检查模式复用同一套 __PROGRESS__ 文案，note 里也可能带路径
        self.assertEqual(
            gc.classify_log_line("  提交缺口 [1/1 100%] · 5 条"), gc.LOG_INFO)


if __name__ == "__main__":
    unittest.main()
