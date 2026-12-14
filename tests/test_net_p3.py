# -*- coding: utf-8 -*-
"""网络层零散缺陷（PR-3 P3 段）。

守的契约（改 `paginate_skipping` / `fetch_image_bytes` 前先读）：

1. **`paginate_skipping` 与 `paginate` 对非 list 响应必须同口径**：把那个单对象
   收进 `items` 再停。旧实现直接 `break`，那一条被静默丢弃——调用方看到的是
   「翻页正常结束」，完全看不出少了一条。
2. **图片「超过大小上限」是确定性失败**：同一个 URL 再拉三次，长度还是那个长度。
   重试只会白等 1s + 2s 并把重试次数耗在改不了的结果上，必须立刻上抛。
   反过来，网络类失败仍要保留重试。

全部离线，不联网。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402


class _SleepRecorder:
    """把 `_sleep` 换成空转，同时记录被调了几次。"""

    def __init__(self, testcase):
        self.calls = 0
        self._orig = ex._sleep

        def fake(seconds):
            self.calls += 1

        ex._sleep = fake
        testcase.addCleanup(setattr, ex, "_sleep", self._orig)


class PaginateSkippingNonListTest(unittest.TestCase):
    """非 list 响应不能被静默丢弃。"""

    def _patch_http_get(self, payload):
        orig = ex.http_get
        seen = []

        def fake(url, token, accept="application/vnd.github+json"):
            seen.append(url)
            return payload, {}

        ex.http_get = fake
        self.addCleanup(setattr, ex, "http_get", orig)
        return seen

    def test_single_object_is_kept(self):
        """单个对象（非 list）→ 收进结果并停止翻页，与 `paginate` 一致。"""
        obj = {"number": 7, "title": "only one"}
        seen = self._patch_http_get(obj)
        got = ex.paginate_skipping(
            "https://api.github.com/repos/o/r/issues", "t", 10, "issues")
        self.assertEqual(got, [obj])
        self.assertEqual(len(seen), 1)

    def test_empty_response_returns_empty(self):
        """空响应仍然是「没有数据」，不能被当成一条空条目收进来。"""
        self._patch_http_get(None)
        got = ex.paginate_skipping(
            "https://api.github.com/repos/o/r/issues", "t", 10, "issues")
        self.assertEqual(got, [])

    def test_paginate_and_skipping_agree(self):
        """两个翻页函数对同一份非 list 响应必须给出同样的结果。"""
        obj = {"number": 1}
        self._patch_http_get(obj)
        a = ex.paginate("https://api.github.com/x", "t", 10, "a")
        b = ex.paginate_skipping("https://api.github.com/x", "t", 10, "b")
        self.assertEqual(a, b)


class ImageSizeLimitTest(unittest.TestCase):
    """超过大小上限不重试。"""

    def _patch_fetch(self, exc):
        orig = ex._fetch_image_once
        calls = []

        def fake(req, timeout, max_bytes):
            calls.append(1)
            raise exc

        ex._fetch_image_once = fake
        self.addCleanup(setattr, ex, "_fetch_image_once", orig)
        return calls

    def test_size_limit_raises_after_single_attempt(self):
        """确定性失败：只试一次就上抛，不白等两次退避。"""
        calls = self._patch_fetch(RuntimeError("超过大小上限 2000000"))
        sleeper = _SleepRecorder(self)
        with self.assertRaises(RuntimeError) as ctx:
            ex.fetch_image_bytes("https://example.com/big.png", None, 2_000_000)
        self.assertIn("超过大小上限", str(ctx.exception))
        self.assertEqual(len(calls), 1, "超过大小上限不该重试")
        self.assertEqual(sleeper.calls, 0, "确定性失败不该有退避等待")

    def test_network_error_still_retries(self):
        """对照用例：普通网络失败仍要重试满 3 次。"""
        calls = self._patch_fetch(RuntimeError("连接被重置"))
        sleeper = _SleepRecorder(self)
        with self.assertRaises(RuntimeError) as ctx:
            ex.fetch_image_bytes("https://example.com/a.png", None, 1024)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeper.calls, 2)
        self.assertIn("下载失败", str(ctx.exception))

    def test_is_size_limit_error_predicate(self):
        self.assertTrue(ex._is_size_limit_error(RuntimeError("超过大小上限 1024")))
        self.assertFalse(ex._is_size_limit_error(RuntimeError("连接被重置")))
        self.assertFalse(ex._is_size_limit_error(ValueError("超过大小上限 1024")))


if __name__ == "__main__":
    unittest.main()
