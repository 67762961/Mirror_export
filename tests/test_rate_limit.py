# -*- coding: utf-8 -*-
"""网络层：限流三段式处理。

守的契约（改 `_rate_limit_wait` / `http_get` 的 403 分支前先读）：

GitHub 官方（docs.github.com → rate-limits-for-the-rest-api）给的处理顺序是
**三段式**，缺任何一段都会出问题：

  1. 有 `Retry-After` → 按它等。**secondary rate limit 常常只给这个**
  2. 否则 `X-RateLimit-Remaining == 0` → 按 `X-RateLimit-Reset` 等（primary limit）
  3. 两者都没有 → 等 ≥60s

旧实现只认第 2 段。于是「只带 Retry-After 的 403」走不到任何等待分支，
直接抛 RuntimeError 打死整轮导出——现场表现是「网络一抖就失败，重跑又好了」。

第 3 段还有个陷阱：**权限不足的 403 与限流的 403 长得一模一样**（都是 403、
都没有 Retry-After）。所以必须读错误正文确认是不是限流，否则一次「Token 没勾
repo 权限」会先白等 3×60s 才报错，用户以为程序卡死。

全部离线，不联网。
"""

import gzip
import json
import sys
import time
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402


class _RecordGate:
    """记录 pause 的假闸门：wait 直接放行，避免用例之间互相拖时间。"""

    def __init__(self):
        self.pauses = []
        self._next_at = 0.0

    def wait(self):
        return

    def pause(self, seconds):
        self.pauses.append(seconds)


def _patch(testcase, fake_urlopen, sleeps=None):
    """替换请求 seam 与 _sleep；sleeps 收集每次等待的秒数。

    mock 落点是 `_fetch_once` 而不是 `urlopen`：`api.github.com` 现在走连接池
    （见 `export._HttpPool`），patch urlopen 已经拦不到请求了。

    同时把 `_GATE` 换成记录型假闸门：限流用例会让整个池子一起暂停，不隔离的话
    真实闸门的 `_next_at` 会被推到 60~90s 后，污染同进程里字母序在后的用例
    （`test_stages` / `test_viewer_js` 等都会跟着等）。
    """
    def fake_fetch(req, timeout=None):
        resp = fake_urlopen(req, timeout)
        return resp.read(), dict(resp.headers)

    saved = ex._fetch_once
    ex._fetch_once = fake_fetch
    testcase.addCleanup(setattr, ex, "_fetch_once", saved)
    bucket = sleeps if sleeps is not None else []
    saved_sleep = ex._sleep
    ex._sleep = lambda s=0, *a, **k: bucket.append(s)
    testcase.addCleanup(setattr, ex, "_sleep", saved_sleep)
    saved_gate = ex._GATE
    ex._GATE = _RecordGate()
    testcase.addCleanup(setattr, ex, "_GATE", saved_gate)
    return bucket


class _FakeResp:
    def __init__(self, payload: bytes, headers: dict | None = None):
        self._payload = payload
        self._pos = 0
        self.headers = headers or {
            "Content-Type": "application/json",
            "X-RateLimit-Remaining": "5000",
        }

    def read(self, n=None):
        if n is None:
            chunk = self._payload[self._pos:]
            self._pos = len(self._payload)
            return chunk
        chunk = self._payload[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Scripted:
    """按脚本依次返回（或抛出）。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def __call__(self, req, timeout=None):
        self.calls += 1
        if not self.script:
            raise AssertionError("urlopen 被调用了超出预期的次数")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _http_error(code, headers=None, body=b"", url="https://api.github.com/x"):
    """构造带 body 的 HTTPError。"""
    class _Body:
        def __init__(self, data):
            self._d = data

        def read(self, n=None):
            return self._d

    return urllib.error.HTTPError(
        url, code, "err", headers or {}, _Body(body))


class RateLimitWaitTest(unittest.TestCase):
    """三段式原语本身的判定顺序。"""

    def test_retry_after_takes_priority(self):
        """第 1 段：有 Retry-After 就用它，哪怕同时也有 Reset 头。"""
        h = {"Retry-After": "17", "X-RateLimit-Remaining": "0",
             "X-RateLimit-Reset": str(int(time.time()) + 9999)}
        self.assertEqual(ex._rate_limit_wait(h), 17.0)

    def test_retry_after_case_insensitive(self):
        self.assertEqual(ex._rate_limit_wait({"retry-after": "5"}), 5.0)

    def test_retry_after_unparsable_falls_back_to_60(self):
        """HTTP-date 形式的 Retry-After 解析不了 → 保守等一分钟。"""
        self.assertEqual(ex._rate_limit_wait({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}), 60.0)

    def test_reset_used_when_remaining_is_zero(self):
        """第 2 段：remaining==0 且有 reset → 按 reset 算。"""
        reset = int(time.time()) + 120
        h = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)}
        wait = ex._rate_limit_wait(h)
        self.assertIsNotNone(wait)
        self.assertAlmostEqual(wait, 121.0, delta=2)

    def test_remaining_nonzero_without_retry_after_returns_none(self):
        """权限 403 的典型形态：没有 Retry-After，remaining 也不是 0。"""
        h = {"X-RateLimit-Remaining": "4321", "X-RateLimit-Reset": str(int(time.time()) + 60)}
        self.assertIsNone(ex._rate_limit_wait(h))

    def test_no_headers_at_all_returns_none(self):
        self.assertIsNone(ex._rate_limit_wait({}))

    def test_reset_missing_waits_full_minute(self):
        """P3-4：`remaining==0` 但**没有** Reset 头 → 必须等 60s，不能只等 1s。

        旧实现 `int(reset or 0) - now + 1` 在这里得到一个大负数，`wait > 0` 为假、
        返回 1.0——配额已经用尽却只等 1 秒，下一次请求必然又是 403，三次重试
        瞬间耗光，导出直接失败。官方第三段就是「没有时间头 → 等 ≥60s」。
        """
        self.assertEqual(ex._rate_limit_wait({"X-RateLimit-Remaining": "0"}), 60.0)

    def test_reset_empty_string_waits_full_minute(self):
        """空串与缺失同口径（服务端偶尔给空值，不能算成 epoch 0）。"""
        h = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": ""}
        self.assertEqual(ex._rate_limit_wait(h), 60.0)

    def test_reset_unparsable_waits_full_minute(self):
        h = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "soon"}
        self.assertEqual(ex._rate_limit_wait(h), 60.0)

    def test_none_headers_returns_none(self):
        self.assertIsNone(ex._rate_limit_wait(None))


class LooksLikeRateLimitTest(unittest.TestCase):
    """区分「限流 403」与「权限 403」——两者响应头完全一样。"""

    def test_primary_rate_limit_text(self):
        self.assertTrue(ex._looks_like_rate_limit(
            '{"message":"API rate limit exceeded for user ID 12345."}'))

    def test_secondary_rate_limit_text(self):
        self.assertTrue(ex._looks_like_rate_limit(
            '{"message":"You have exceeded a secondary rate limit."}'))

    def test_permission_denied_is_not_rate_limit(self):
        self.assertFalse(ex._looks_like_rate_limit(
            '{"message":"Resource not accessible by personal access token"}'))

    def test_empty_detail_is_not_rate_limit(self):
        self.assertFalse(ex._looks_like_rate_limit(""))
        self.assertFalse(ex._looks_like_rate_limit(None))


class HttpGetRateLimitBranchTest(unittest.TestCase):
    """http_get 的 403 分支：三段式真的接进去了。"""

    def test_retry_after_is_honoured_and_then_retries(self):
        """只带 Retry-After 的 403（旧代码会直接抛）→ 现在应等待后重试成功。"""
        err = _http_error(403, {"Retry-After": "3", "X-RateLimit-Remaining": "4321"})
        fake = _Scripted([err, _FakeResp(b'{"ok": 1}')])
        sleeps = _patch(self, fake)
        obj, _ = ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(obj, {"ok": 1})
        self.assertEqual(fake.calls, 2)
        self.assertEqual(sleeps, [3.0])

    def test_no_headers_but_rate_limit_body_waits_60s(self):
        """既无 Retry-After 也无 Reset，但正文是限流文案 → 等 60s 再试。"""
        body = gzip.compress(json.dumps(
            {"message": "API rate limit exceeded for user ID 1."}).encode())
        err = _http_error(403, {"Content-Encoding": "gzip", "X-RateLimit-Remaining": "4321"}, body)
        fake = _Scripted([err, _FakeResp(b'{"ok": 1}')])
        sleeps = _patch(self, fake)
        obj, _ = ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(obj, {"ok": 1})
        self.assertEqual(fake.calls, 2)
        self.assertEqual(sleeps, [60.0])

    def test_permission_403_fails_fast_without_waiting(self):
        """权限 403：必须立刻抛，不能白等 3×60s。

        这是第 3 段最容易写错的地方——无脑等 60s 会让「Token 没权限」
        看起来像程序卡死。
        """
        body = json.dumps(
            {"message": "Resource not accessible by personal access token"}).encode()
        err = _http_error(403, {"X-RateLimit-Remaining": "4321"}, body)
        fake = _Scripted([err])
        sleeps = _patch(self, fake)
        with self.assertRaises(RuntimeError) as ctx:
            ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(fake.calls, 1, "权限 403 不应重试")
        self.assertEqual(sleeps, [], "权限 403 不应等待")
        self.assertIn("Resource not accessible", str(ctx.exception))
        # 提示必须还在（被新分支抢走就没了）
        self.assertIn("Token 权限不足", str(ctx.exception))

    def test_429_without_headers_waits_60s(self):
        """429 天然是限流，即使正文空也按限流处理。"""
        body = json.dumps({"message": "You have exceeded a secondary rate limit."}).encode()
        err = _http_error(429, {}, body)
        fake = _Scripted([err, _FakeResp(b'{"ok": 1}')])
        sleeps = _patch(self, fake)
        obj, _ = ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(obj, {"ok": 1})
        self.assertEqual(sleeps, [60.0])

    def test_wait_is_capped_at_90s(self):
        """Reset 在一小时后：单次等待仍不超过 90s（与旧行为一致）。"""
        err = _http_error(403, {
            "Retry-After": "3600",
            "X-RateLimit-Remaining": "0",
        })
        fake = _Scripted([err, _FakeResp(b'{"ok": 1}')])
        sleeps = _patch(self, fake)
        ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(sleeps, [90.0])


class RemainingZeroOnlyTest(unittest.TestCase):
    """成功路径：只有 remaining 确实为 0 才主动等待。"""

    def test_remaining_4_does_not_wait(self):
        """旧实现是 `remaining < 5` → 剩 4 次就干等一小时。官方说该值会抖。"""
        resp = _FakeResp(b'{"ok": 1}', {
            "Content-Type": "application/json",
            "X-RateLimit-Remaining": "4",
            "X-RateLimit-Reset": str(int(time.time()) + 3600),
        })
        fake = _Scripted([resp])
        sleeps = _patch(self, fake)
        obj, _ = ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(obj, {"ok": 1})
        self.assertEqual(sleeps, [], "剩 4 次不应等待")

    def test_remaining_0_waits(self):
        resp = _FakeResp(b'{"ok": 1}', {
            "Content-Type": "application/json",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(int(time.time()) + 30),
        })
        fake = _Scripted([resp])
        sleeps = _patch(self, fake)
        ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(len(sleeps), 1)
        self.assertGreater(sleeps[0], 0)
        self.assertLessEqual(sleeps[0], 90)


class GraphqlRateLimitTest(unittest.TestCase):
    """graphql_post 有同一个缺口，必须同样修。"""

    def test_graphql_retry_after_is_honoured(self):
        err = _http_error(403, {"Retry-After": "2", "X-RateLimit-Remaining": "4321"},
                          url="https://api.github.com/graphql")
        fake = _Scripted([err, _FakeResp(b'{"data": {"viewer": {"login": "x"}}}')])
        sleeps = _patch(self, fake)
        obj = ex.graphql_post("t", "query { viewer { login } }")
        self.assertEqual(obj, {"data": {"viewer": {"login": "x"}}})
        self.assertEqual(sleeps, [2.0])

    def test_graphql_permission_403_fails_fast(self):
        body = json.dumps({"message": "Bad credentials"}).encode()
        err = _http_error(401, {"X-RateLimit-Remaining": "4321"}, body,
                          url="https://api.github.com/graphql")
        fake = _Scripted([err])
        sleeps = _patch(self, fake)
        with self.assertRaises(RuntimeError):
            ex.graphql_post("t", "query { viewer { login } }")
        self.assertEqual(sleeps, [])


class GatePauseTest(unittest.TestCase):
    """限流等待必须同时暂停**全局**闸门，而不是只让当前线程睡。

    背景：`_RateGate.pause()` 曾经是死代码（只有 `tests/test_parallel.py` 调它），
    撞 429 时 6 个 worker 各自退避、轮流再撞 —— 文档宣称的「429 全局降速」
    从未生效。这几条用例钉住「该暂停时确实暂停、不该暂停时一次都不许停」。
    """

    def test_http_403_retry_after_pauses_pool(self):
        """Retry-After: 3600 → 闸门只停 RATE_LIMIT_NAP_MAX(90s)，不是一小时。"""
        err = _http_error(403, {"Retry-After": "3600", "X-RateLimit-Remaining": "4321"})
        fake = _Scripted([err, _FakeResp(b'{"ok": 1}')])
        sleeps = _patch(self, fake)
        ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(ex._GATE.pauses, [90.0])
        self.assertEqual(sleeps, [90.0], "闸门与当前线程必须用同一个截断值")

    def test_http_429_without_headers_pauses_pool(self):
        """429 天然是限流：没有时间头也按 60s 暂停整个池子。"""
        body = json.dumps(
            {"message": "You have exceeded a secondary rate limit."}).encode()
        err = _http_error(429, {}, body)
        fake = _Scripted([err, _FakeResp(b'{"ok": 1}')])
        _patch(self, fake)
        ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(ex._GATE.pauses, [60.0])

    def test_graphql_403_pauses_pool(self):
        """graphql_post 有同一个缺口，必须同样暂停。"""
        err = _http_error(403, {"Retry-After": "2", "X-RateLimit-Remaining": "4321"},
                          url="https://api.github.com/graphql")
        fake = _Scripted([err, _FakeResp(b'{"data": {"viewer": {"login": "x"}}}')])
        _patch(self, fake)
        ex.graphql_post("t", "query { viewer { login } }")
        self.assertEqual(ex._GATE.pauses, [2.0])

    def test_permission_403_does_not_pause(self):
        """权限 403 立刻失败：不能白停整个池子 90s，再把报错拖到三分钟后。"""
        body = json.dumps(
            {"message": "Resource not accessible by personal access token"}).encode()
        err = _http_error(403, {"X-RateLimit-Remaining": "4321"}, body)
        fake = _Scripted([err])
        _patch(self, fake)
        with self.assertRaises(RuntimeError):
            ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(ex._GATE.pauses, [])

    def test_500_backoff_does_not_pause(self):
        """服务端 5xx 是传输层退避，暂停全局闸门没用，还会混淆两种语义。"""
        err = _http_error(500, {}, b"")
        fake = _Scripted([err, _FakeResp(b'{"ok": 1}')])
        _patch(self, fake)
        ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(ex._GATE.pauses, [])

    def test_remaining_zero_success_path_pauses_pool(self):
        """配额已确认耗尽：这次的等待同样要让整个池子一起停。"""
        resp = _FakeResp(b'{"ok": 1}', {
            "Content-Type": "application/json",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(int(time.time()) + 30),
        })
        fake = _Scripted([resp])
        sleeps = _patch(self, fake)
        ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(len(ex._GATE.pauses), 1)
        self.assertEqual(ex._GATE.pauses, sleeps)
        self.assertLessEqual(ex._GATE.pauses[0], 90)


class BranchOrderStillIntactTest(unittest.TestCase):
    """C2 改了 403 分支，不能因此抢走 HTTPError / URLError 的特化处理。"""

    def test_404_still_raises_without_retry(self):
        body = json.dumps({"message": "Not Found"}).encode()
        err = _http_error(404, {}, body)
        fake = _Scripted([err])
        sleeps = _patch(self, fake)
        with self.assertRaises(RuntimeError) as ctx:
            ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(fake.calls, 1)
        self.assertEqual(sleeps, [])
        self.assertIn("资源不存在", str(ctx.exception))

    def test_500_still_retries_with_backoff(self):
        err = _http_error(500, {}, b"")
        fake = _Scripted([err, _FakeResp(b'{"ok": 1}')])
        sleeps = _patch(self, fake)
        obj, _ = ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(obj, {"ok": 1})
        self.assertEqual(len(sleeps), 1, "500 应退避一次后重试")


if __name__ == "__main__":
    unittest.main()
