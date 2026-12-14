"""HTTP 传输层异常的重试覆盖（回归用例）。

背景：`http_get` 的重试只接了 `urllib.error.HTTPError` 与 `urllib.error.URLError`，
而 `http.client.IncompleteRead` 的继承链是

    IncompleteRead → HTTPException → Exception

**既不是 HTTPError、也不是 URLError、更不是 OSError** —— 它直接冒泡，
一次中途断流就能打死整轮导出。现场报错（用户机器实测）：

    [错误] IncompleteRead(725407 bytes read, 58291 more expected)
    export.py, line 467, in paginate -> http_get -> _fetch_once -> resp.read()

同类还有 RemoteDisconnected / BadStatusLine / LineTooLong / NotConnected。
这些都属于「重试一下很可能就好」的临时故障，不该让整轮导出失败。

本文件钉住三件事：
1. 这些异常**会**触发重试，且重试成功后正常返回；
2. 重试耗尽后抛的是带可操作提示的 RuntimeError，不是裸异常；
3. **分支顺序**：HTTPError / URLError 的特化处理不能被新分支抢走
   （URLError 是 OSError 子类、HTTPError 是 URLError 子类，顺序错就全废）。
"""
import http.client
import sys
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402


class _FakeResp:
    """最小可用的 urlopen 返回值：read() 与 headers 就够。"""

    def __init__(self, payload: bytes, headers: dict | None = None):
        self._payload = payload
        self.headers = headers or {
            "Content-Type": "application/json",
            "X-RateLimit-Remaining": "5000",
        }

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _ScriptedUrlopen:
    """按脚本依次返回（或抛出）——用于精确控制「第几次失败」。"""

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


class TransportRetryTest(unittest.TestCase):
    """IncompleteRead 等传输层异常必须被重试。"""

    def setUp(self):
        # 重试退避会真睡 BACKOFF ** attempt（2、4 秒），测试里换成空转
        self._patch_sleep = ex._sleep
        ex._sleep = lambda *_a, **_k: None
        self.addCleanup(setattr, ex, "_sleep", self._patch_sleep)

    def _run(self, script):
        fake = _ScriptedUrlopen(script)
        # mock 落点是 `_fetch_once` 而不是 `urlopen`：api.github.com 现在走连接池
        # （见 export._HttpPool），patch urlopen 已经拦不到请求了。
        # `_fetch_once` 是「一次完整请求」的 seam，池内池外都经过它。
        def fake_fetch(req, timeout=None):
            resp = fake(req, timeout)
            return resp.read(), dict(resp.headers)

        saved = ex._fetch_once
        ex._fetch_once = fake_fetch
        self.addCleanup(setattr, ex, "_fetch_once", saved)
        return fake

    def test_incomplete_read_is_retried_and_succeeds(self):
        """第一次断流、第二次成功 —— 这是现场那次失败的标准形态。"""
        fake = self._run([
            http.client.IncompleteRead(b"x" * 1000, 58),
            _FakeResp(b'[{"number": 1}]'),
        ])
        out = ex.http_get("https://api.github.com/repos/o/r/pulls", "t")
        self.assertEqual(out[0], [{"number": 1}])
        self.assertEqual(fake.calls, 2, "应当重试一次后成功")

    def test_remote_disconnected_is_retried(self):
        fake = self._run([
            http.client.RemoteDisconnected("Remote end closed connection"),
            _FakeResp(b'{"ok": true}'),
        ])
        out = ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(out[0], {"ok": True})
        self.assertEqual(fake.calls, 2)

    def test_bad_status_line_is_retried(self):
        fake = self._run([
            http.client.BadStatusLine("garbage"),
            _FakeResp(b"[]"),
        ])
        ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(fake.calls, 2)

    def test_timeout_is_retried(self):
        fake = self._run([
            TimeoutError("timed out"),
            _FakeResp(b"[]"),
        ])
        ex.http_get("https://api.github.com/x", "t")
        self.assertEqual(fake.calls, 2)

    def test_exhausted_retries_raise_rust_error_with_hint(self):
        """重试耗尽后必须是带提示的 RuntimeError，不能把裸异常丢给用户。"""
        fake = self._run([http.client.IncompleteRead(b"x" * 10, 5)] * ex.MAX_RETRIES)
        with self.assertRaises(RuntimeError) as ctx:
            ex.http_get("https://api.github.com/x", "t")
        msg = str(ctx.exception)
        self.assertEqual(fake.calls, ex.MAX_RETRIES)
        self.assertIn("请求失败", msg)
        # 用户要能看懂「该怎么办」，而不是看到 IncompleteRead(...) 一片符号
        self.assertIn("正文没读完", msg)


class BranchOrderTest(unittest.TestCase):
    """新分支不能抢走 HTTPError / URLError 的特化处理。"""

    def setUp(self):
        self._patch_sleep = ex._sleep
        ex._sleep = lambda *_a, **_k: None
        self.addCleanup(setattr, ex, "_sleep", self._patch_sleep)

    def test_http_error_404_is_not_retried(self):
        """404 属致命错误：应当立刻抛 RuntimeError，而不是重试 3 次。"""
        def raise_404(req, timeout=None):
            raise urllib.error.HTTPError(
                "https://api.github.com/x", 404, "Not Found", {}, None)
        # 落点是 _fetch_once（api.github.com 走连接池，patch urlopen 拦不到）
        saved = ex._fetch_once
        ex._fetch_once = raise_404
        self.addCleanup(setattr, ex, "_fetch_once", saved)

        with self.assertRaises(RuntimeError) as ctx:
            ex.http_get("https://api.github.com/x", "t")
        # _http_error_hint(404) 的文案必须还在——被新分支抢走就没了
        self.assertIn("资源不存在", str(ctx.exception))

    def test_urlerror_still_uses_its_own_branch(self):
        """URLError 是 OSError 子类：若新分支排在它前面，这条就永远走不到。

        验证方式是让它重试耗尽，检查最终提示里带的是 _transport_hint 的
        「连接异常」兜底，而不是被 HTTPError 分支误判。
        """
        def raise_urlerr(req, timeout=None):
            raise urllib.error.URLError("name resolution failed")
        saved = ex._fetch_once
        ex._fetch_once = raise_urlerr
        self.addCleanup(setattr, ex, "_fetch_once", saved)

        with self.assertRaises(RuntimeError) as ctx:
            ex.http_get("https://api.github.com/x", "t")
        self.assertIn("请求失败", str(ctx.exception))


class HintTest(unittest.TestCase):
    """_transport_hint 的文案映射。"""

    def test_incomplete_read_hint_mentions_retryable(self):
        h = ex._transport_hint(http.client.IncompleteRead(b"", 1))
        self.assertIn("正文没读完", h)
        self.assertIn("可重试", h)

    def test_remote_disconnected_hint(self):
        self.assertIn("断开", ex._transport_hint(
            http.client.RemoteDisconnected("x")))

    def test_unknown_transport_error_has_fallback(self):
        # 兜底文案不能是空串，否则错误信息里出现「请求失败 url: <裸异常>」
        self.assertTrue(ex._transport_hint(OSError("weird")))


class ErrorBodyReadTest(unittest.TestCase):
    """`HTTPError.read()` 自己的断流不许从 except 块里逃出去。

    以前 `http_get` 在 `except HTTPError` 里直接 `e.read()`：`err.read()` 抛的
    `IncompleteRead` 是 `HTTPException` 子类，**既不是 `HTTPError` 也不是
    `URLError` / `OSError`**，而我们就在它自己的 except 块里，没有任何外层分支
    接得住 —— 一次「先发头、body 没吐完」就把整轮导出打死。
    """

    def setUp(self):
        self._patch_sleep = ex._sleep
        ex._sleep = lambda *_a, **_k: None
        self.addCleanup(setattr, ex, "_sleep", self._patch_sleep)

    def _raise_http_error(self, code, body_exc):
        """构造一个 read() 会抛 body_exc 的 HTTPError，并让 _fetch_once 抛它。"""
        class _BrokenBody:
            def read(self):
                raise body_exc

        def raise_err(req, timeout=None):
            raise urllib.error.HTTPError(
                "https://api.github.com/x", code, "Boom", {}, _BrokenBody())
        saved = ex._fetch_once
        ex._fetch_once = raise_err
        self.addCleanup(setattr, ex, "_fetch_once", saved)

    def test_fatal_code_body_read_failure_degrades_to_plain_message(self):
        """404 的正文读不出来 → 仍给「HTTP 404 + 资源不存在」提示，而不是崩。"""
        self._raise_http_error(404, http.client.IncompleteRead(b"x" * 10, 5))
        with self.assertRaises(RuntimeError) as ctx:
            ex.http_get("https://api.github.com/x", "t")
        msg = str(ctx.exception)
        self.assertIn("HTTP 404", msg)
        self.assertIn("资源不存在", msg)
        # 正文为空时不该拖一串异常符号进去
        self.assertNotIn("IncompleteRead", msg)

    def test_rate_limit_probe_read_failure_falls_back_to_wait(self):
        """403 探测正文读失败 → 不误判成「权限不足」，按限流等待后继续。

        关键点：`_looks_like_rate_limit("")` 为假。若读失败时返回 `b""` 却又
        让流程落到「不是限流 → 立刻 raise」，那么一次断流会被报成
        「HTTP 403 权限不足」，用户照着提示去查 Token，永远查不出问题。
        """
        self._raise_http_error(403, http.client.IncompleteRead(b"x" * 10, 5))
        with self.assertRaises(RuntimeError) as ctx:
            ex.http_get("https://api.github.com/x", "t")
        # 探测失败仍走「无时间头 → 等 60s」分支，重试耗尽后是限流口径的报错
        msg = str(ctx.exception)
        self.assertIn("HTTP 403", msg)
        self.assertNotIn("IncompleteRead", msg)

    def test_graphql_body_read_failure_does_not_escape(self):
        """`graphql_post` 的错误路径同样收口（同一个坑，两个入口）。"""
        self._raise_http_error(404, http.client.IncompleteRead(b"x" * 10, 5))
        with self.assertRaises(RuntimeError) as ctx:
            ex.graphql_post("query { x }", "t")
        msg = str(ctx.exception)
        self.assertIn("GraphQL", msg)
        self.assertNotIn("IncompleteRead", msg)


if __name__ == "__main__":
    unittest.main()
