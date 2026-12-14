# -*- coding: utf-8 -*-
"""stdout 编码兜底与整行原子性。

背景（P1-21★）：中文 Windows 控制台是 GBK，`print` 遇到 GBK 编不出来的字符
（emoji、`↳`、CJK 扩展区）会抛 `UnicodeEncodeError`。这些字符有两个来源：
我们自己写的装饰符，以及**上游可控文本**——commit 首行、PR 标题、tag 名。
`log()` 早就兜住了，但 `progress()` 里的机器行 `__PROGRESS__{json}` 是裸
`print`，于是「只是显示」的这一步能把整轮导出打死在进度上报处。

本文件钉住三件事：
1. `log()` 与 `progress()` 共用 `_safe_print()`，GBK 控制台下都不抛；
2. 机器行在编码失败时**仍然完整写出**（GUI 侧还能解析出这一帧）；
3. 写 stdout 是**整行原子**的：并发段两个 worker 不会把一行切成两半。
"""
import io
import json
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402


class _GbkStdout:
    """模拟 GBK 控制台：编不出来的字符直接抛 UnicodeEncodeError。

    真实的 `sys.stdout`（TextIOWrapper）就是这个行为，这里只是把它可控化。
    """

    encoding = "gbk"

    def __init__(self):
        self.chunks = []

    def write(self, s):
        # 与 TextIOWrapper 同口径：先按 encoding 编码，编不出来就抛
        s.encode(self.encoding)
        self.chunks.append(s)
        return len(s)

    def flush(self):
        pass

    def getvalue(self):
        return "".join(self.chunks)


class _FailingStdout:
    """记录写了几次：用于验证「先抛 UnicodeEncodeError、再降级重写」的路径。"""

    encoding = "gbk"

    def __init__(self):
        self.lines = []
        self.calls = 0

    def write(self, s):
        self.calls += 1
        if self.calls == 1:
            raise UnicodeEncodeError("gbk", s, 0, 1, "illegal multibyte sequence")
        self.lines.append(s)
        return len(s)

    def flush(self):
        pass


class SafePrintTest(unittest.TestCase):
    def setUp(self):
        self._saved = sys.stdout

    def tearDown(self):
        sys.stdout = self._saved

    def test_log_survives_gbk_unencodable_text(self):
        """emoji 打不出去时降级成 `?`，而不是抛异常打死导出。"""
        fake = _GbkStdout()
        sys.stdout = fake
        ex.log("提交说明：修复登录 🎉")  # 不应抛
        out = fake.getvalue()
        self.assertIn("修复登录", out)
        # 编不出来的字符被替换，不是整行丢掉
        self.assertTrue(out.strip())

    def test_progress_machine_line_survives_gbk(self):
        """机器行同样要活下来，且 `__PROGRESS__` 前缀完整（GUI 靠它认行）。"""
        fake = _GbkStdout()
        sys.stdout = fake
        ex.reset_progress()
        ex.progress("拉取 commits", 1, 10, note="fix: 支持 🎉 emoji")
        out = fake.getvalue()
        self.assertIn("__PROGRESS__", out)
        # 取出机器行，必须仍能解析成 JSON
        line = [ln for ln in out.splitlines() if ln.startswith("__PROGRESS__")][0]
        payload = json.loads(line[len("__PROGRESS__"):])
        self.assertEqual(payload["stage"], "拉取 commits")
        self.assertEqual(payload["done"], 1)

    def test_progress_falls_back_when_first_write_raises(self):
        """降级路径：第一次 write 抛 UnicodeEncodeError → 换可编码文本再写一次。"""
        fake = _FailingStdout()
        sys.stdout = fake
        ex._safe_print("emoji 🎉 行")
        # `print` 一次调用会 write 正文 + 换行两段，这里只看拼起来的整行
        self.assertIn("emoji", "".join(fake.lines))
        self.assertEqual(fake.calls, 3, "第一次写抛错后应重新写一遍正文与换行")

    def test_safe_print_is_atomic_across_threads(self):
        """整行原子：并发写时不许出现两行交错。

        `print` 内部是多次 write，不锁就会把一行切成「前半行 + 别人整行 +
        后半行」——机器行被撕开时 GUI 直接丢帧，日志也会串味。
        """
        fake = _GbkStdout()
        sys.stdout = fake

        def worker(tag):
            for i in range(20):
                ex._safe_print(f"{tag}-{i}")

        threads = [threading.Thread(target=worker, args=(t,)) for t in ("A", "B", "C")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        lines = [ln for ln in fake.getvalue().splitlines() if ln]
        self.assertEqual(len(lines), 60)
        for ln in lines:
            # 每一行都必须是完整的「tag-i」，不能掺进别的 tag
            tag, _, num = ln.partition("-")
            self.assertIn(tag, ("A", "B", "C"), f"行被切开了: {ln!r}")
            self.assertTrue(num.isdigit(), f"行被切开了: {ln!r}")

    def test_progress_and_log_share_the_same_lock(self):
        """两者必须共用一把锁，否则进度行与日志行仍会互相穿插。"""
        self.assertIs(ex._PRINT_LOCK, getattr(ex, "_PRINT_LOCK"))
        # log 与 progress 都走 _safe_print：换掉它，两边都要跟着变。
        # progress 自己会写两行（人类可读行 + `__PROGRESS__` 机器行）。
        calls = []
        saved = ex._safe_print
        ex._safe_print = lambda m: calls.append(m)
        try:
            ex.log("hello")
            ex.reset_progress()
            ex.progress("阶段", 1, 2, note="n")
        finally:
            ex._safe_print = saved
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], "hello")
        self.assertIn("阶段", calls[1])
        self.assertTrue(calls[2].startswith("__PROGRESS__"))


if __name__ == "__main__":
    unittest.main()
