# -*- coding: utf-8 -*-
"""网络层：gzip 请求/解压。

守的契约（改 `http_get` / `graphql_post` / `_gzip_decode` 前先读）：

1. **请求必须带 `Accept-Encoding: gzip`**。实测带宽降到 1/4~1/6。
2. **响应必须按 `Content-Encoding` 解压**，否则 `json.loads` 直接炸。
3. **错误响应的 body 同样可能是 gzip 的**——这是最容易漏的一处，
   漏了会让错误提示变成一片乱码，用户完全看不懂发生了什么。
4. **图片下载不能加这个头**：`_fetch_image_once` 按 `Content-Length`
   判断是否超过 max_bytes，而压缩后的长度与解压后不是一回事。
5. **成功路径解码失败必须抛 `GzipDecodeError`**，让重试循环接手；只有「拼错误
   详情」的路径允许 `strict=False` 回退成明文（那几处只取前 300 字，best-effort
   是对的）。回退成「仍是 gzip 的字节」只是把崩溃点推到 `UnicodeDecodeError`，
   而那个类型没有被任何 except 覆盖，串行调用点会直接「导出失败」退出。
6. **`Content-Encoding` 允许逗号列表**（代理常加 `, identity`）：只认精确等于
   `"gzip"` 会让 `gzip, br` 静默不解压。

全部离线，不联网。
"""

import gzip
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402


class _FakeResp:
    """最小可用的 urlopen 返回值。"""

    def __init__(self, payload: bytes, headers: dict | None = None):
        self._payload = payload
        self._pos = 0
        self.headers = headers or {
            "Content-Type": "application/json",
            "X-RateLimit-Remaining": "5000",
        }

    def read(self, n=None):
        """支持无参读全部，也支持 `read(65536)` 分块（图片下载走后者）。"""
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


class _CaptureUrlopen:
    """记录被调用时看到的请求头，并返回预设响应。"""

    def __init__(self, payload: bytes, headers: dict | None = None):
        self.payload = payload
        self.headers = headers
        self.seen_headers: list[dict] = []
        self.calls = 0

    def __call__(self, req, timeout=None):
        self.calls += 1
        self.seen_headers.append(dict(req.headers))
        return _FakeResp(self.payload, self.headers)


def _patch_urlopen(testcase, fake):
    """把 mock 落在 `_fetch_once` 上（api.github.com 走连接池，patch urlopen 拦不到）。"""
    def fake_fetch(req, timeout=None):
        resp = fake(req, timeout)
        return resp.read(), dict(resp.headers)

    saved = ex._fetch_once
    ex._fetch_once = fake_fetch
    testcase.addCleanup(setattr, ex, "_fetch_once", saved)
    # 退避等待换成空转，避免测试真睡
    saved_sleep = ex._sleep
    ex._sleep = lambda *_a, **_k: None
    testcase.addCleanup(setattr, ex, "_sleep", saved_sleep)


class GzipRequestHeaderTest(unittest.TestCase):
    """请求侧：必须真的发出 Accept-Encoding: gzip。"""

    def test_http_get_sends_accept_encoding_gzip(self):
        fake = _CaptureUrlopen(b'{"ok": 1}')
        _patch_urlopen(self, fake)
        ex.http_get("https://api.github.com/repos/x/y", "t")
        self.assertEqual(fake.calls, 1)
        # urllib 会把头名规范化成 Accept-encoding
        keys = {k.lower() for k in fake.seen_headers[0]}
        self.assertIn("accept-encoding", keys)
        val = {k.lower(): v for k, v in fake.seen_headers[0].items()}["accept-encoding"]
        self.assertEqual(val, "gzip")

    def test_graphql_post_sends_accept_encoding_gzip(self):
        fake = _CaptureUrlopen(b'{"data": {"viewer": {"login": "x"}}}')
        _patch_urlopen(self, fake)
        ex.graphql_post("t", "query { viewer { login } }")
        keys = {k.lower(): v for k, v in fake.seen_headers[0].items()}
        self.assertEqual(keys.get("accept-encoding"), "gzip")

    def test_image_download_does_not_send_accept_encoding(self):
        """图片按 Content-Length 判上限，加 gzip 会让 2MB 的语义错乱。

        图片**不走连接池**（会 302），所以这里 patch 的仍是 urlopen。
        """
        fake = _CaptureUrlopen(b"\x89PNG", {"Content-Type": "image/png"})
        saved = ex.urllib.request.urlopen
        ex.urllib.request.urlopen = fake
        self.addCleanup(setattr, ex.urllib.request, "urlopen", saved)
        ex.fetch_image_bytes("https://example.com/a.png", None, 1024)
        keys = {k.lower() for k in fake.seen_headers[0]}
        self.assertNotIn("accept-encoding", keys)


class GzipDecodeTest(unittest.TestCase):
    """解压原语本身的边界。"""

    def test_identity_passes_through(self):
        body = b'{"a": 1}'
        self.assertEqual(ex._gzip_decode(body, {}), body)

    def test_missing_header_passes_through(self):
        body = b"hello"
        self.assertEqual(ex._gzip_decode(body, {"Content-Type": "text/plain"}), body)

    def test_gzip_body_is_decoded(self):
        raw = gzip.compress(b'{"a": 1}')
        self.assertEqual(ex._gzip_decode(raw, {"Content-Encoding": "gzip"}), b'{"a": 1}')

    def test_header_case_insensitive(self):
        raw = gzip.compress(b"x")
        self.assertEqual(ex._gzip_decode(raw, {"content-encoding": "GZIP"}), b"x")

    def test_multi_value_header_is_decoded(self):
        """`gzip, identity` 这类逗号列表必须解压（旧实现精确匹配会静默跳过）。"""
        raw = gzip.compress(b'{"a": 1}')
        self.assertEqual(
            ex._gzip_decode(raw, {"Content-Encoding": "gzip, identity"}), b'{"a": 1}')
        self.assertEqual(
            ex._gzip_decode(raw, {"Content-Encoding": "br, gzip"}), b'{"a": 1}')

    def test_identity_coding_passes_through(self):
        """只声明 identity / 别的编码时不动正文。"""
        body = b'{"a": 1}'
        self.assertEqual(ex._gzip_decode(body, {"Content-Encoding": "identity"}), body)
        self.assertEqual(ex._gzip_decode(body, {"Content-Encoding": "br"}), body)

    def test_broken_stream_raises_in_strict_mode(self):
        """声明 gzip 却发明文：默认（成功路径）必须抛，交给重试循环。"""
        body = b'{"a": 1}'
        with self.assertRaises(ex.GzipDecodeError):
            ex._gzip_decode(body, {"Content-Encoding": "gzip"})

    def test_corrupt_deflate_stream_raises(self):
        """结构损坏的 deflate 流抛 `zlib.error`，必须被包成 `GzipDecodeError`。

        关键点：`zlib.error` 的 MRO 里**没有** `OSError`，只接
        `(OSError, EOFError)` 会漏掉它，异常随即穿过 `http_get` 的三层 except。
        """
        body = b"\x1f\x8b\x08\x00" + b"\x00" * 40
        with self.assertRaises(ex.GzipDecodeError):
            ex._gzip_decode(body, {"Content-Encoding": "gzip"})

    def test_truncated_gzip_stream_raises(self):
        """合法 gzip 流被截断（`EOFError`）同样要抛。"""
        body = gzip.compress(b"hello world")[:10]
        with self.assertRaises(ex.GzipDecodeError):
            ex._gzip_decode(body, {"Content-Encoding": "gzip"})

    def test_non_strict_mode_still_falls_back(self):
        """拼错误详情的路径用 `strict=False`：坏流回退成原字节，不能顶掉提示。"""
        body = b"\x1f\x8b\x08\x00" + b"\x00" * 40
        self.assertEqual(
            ex._gzip_decode(body, {"Content-Encoding": "gzip"}, strict=False), body)

    def test_empty_body_is_safe(self):
        self.assertEqual(ex._gzip_decode(b"", {"Content-Encoding": "gzip"}), b"")


class GzipSuccessPathTest(unittest.TestCase):
    """成功路径：压缩响应要能解析成 dict，而不是抛 UnicodeDecodeError。"""

    def test_http_get_parses_gzipped_json(self):
        payload = {"number": 42, "title": "测试"}
        raw = gzip.compress(json.dumps(payload).encode("utf-8"))
        fake = _CaptureUrlopen(raw, {
            "Content-Type": "application/json",
            "Content-Encoding": "gzip",
            "X-RateLimit-Remaining": "5000",
        })
        _patch_urlopen(self, fake)
        obj, headers = ex.http_get("https://api.github.com/repos/x/y/pulls/42", "t")
        self.assertEqual(obj, payload)
        self.assertEqual(headers.get("Content-Encoding"), "gzip")

    def test_http_get_returns_raw_bytes_for_non_json(self):
        raw = gzip.compress("文件内容".encode("utf-8"))
        fake = _CaptureUrlopen(raw, {
            "Content-Type": "text/plain",
            "Content-Encoding": "gzip",
            "X-RateLimit-Remaining": "5000",
        })
        _patch_urlopen(self, fake)
        body, _ = ex.http_get(
            "https://api.github.com/repos/x/y/contents/a.txt", "t",
            accept="application/vnd.github.raw")
        self.assertEqual(body.decode("utf-8"), "文件内容")

    def test_http_get_retries_then_fails_cleanly_on_corrupt_gzip_body(self):
        """坏流要重试，耗尽后给「解压失败」的可读提示，而不是 `UnicodeDecodeError`。

        以前这里回退成明文，`json.loads` 才炸——崩溃点被推到没有 except 覆盖的
        类型上。现在由 `GzipDecodeError` 走重试循环，最终包成带 hint 的 RuntimeError。
        """
        body = b"\x1f\x8b\x08\x00" + b"\x00" * 40
        fake = _CaptureUrlopen(body, {
            "Content-Type": "text/plain",
            "Content-Encoding": "gzip",
            "X-RateLimit-Remaining": "5000",
        })
        _patch_urlopen(self, fake)
        with self.assertRaises(RuntimeError) as ctx:
            ex.http_get(
                "https://api.github.com/repos/x/y/contents/a.txt", "t",
                accept="application/vnd.github.raw")
        msg = str(ctx.exception)
        self.assertIn("解压失败", msg)
        # 重试到上限：MAX_RETRIES 次都试过才算耗尽
        self.assertEqual(fake.calls, ex.MAX_RETRIES)

    def test_graphql_post_parses_gzipped_json(self):
        payload = {"data": {"repository": {"name": "x"}}}
        raw = gzip.compress(json.dumps(payload).encode("utf-8"))
        fake = _CaptureUrlopen(raw, {
            "Content-Type": "application/json",
            "Content-Encoding": "gzip",
            "X-RateLimit-Remaining": "5000",
        })
        _patch_urlopen(self, fake)
        self.assertEqual(ex.graphql_post("t", "query { x }"), payload)


class GzipErrorPathTest(unittest.TestCase):
    """错误路径：403 的 body 也是 gzip 的，漏解压会让提示变乱码。"""

    def test_http_error_body_is_decoded(self):
        import urllib.error

        detail = {"message": "API rate limit exceeded", "hint": "请稍后再试"}
        raw = gzip.compress(json.dumps(detail, ensure_ascii=False).encode("utf-8"))

        class _ErrResp:
            def read(self):
                return raw

        err = urllib.error.HTTPError(
            "https://api.github.com/x", 404, "Not Found",
            {"Content-Encoding": "gzip"}, _ErrResp())

        def raise_it(req, timeout=None):
            raise err

        _patch_urlopen(self, raise_it)
        with self.assertRaises(RuntimeError) as ctx:
            ex.http_get("https://api.github.com/x", "t")
        msg = str(ctx.exception)
        # 解压成功 → 能看到明文 JSON，而不是 b'\x1f\x8b...' 或乱码
        self.assertIn("rate limit exceeded", msg)
        self.assertNotIn("\\x1f\\x8b", msg)

    def test_corrupt_gzip_error_body_keeps_hint(self):
        """错误正文是损坏 gzip：既不能抛 `zlib.error`，也不能顶掉 `_http_error_hint`。"""
        import urllib.error

        body = b"\x1f\x8b\x08\x00" + b"\x00" * 40

        class _ErrResp:
            def read(self):
                return body

        err = urllib.error.HTTPError(
            "https://api.github.com/x", 404, "Not Found",
            {"Content-Encoding": "gzip"}, _ErrResp())

        def raise_it(req, timeout=None):
            raise err

        _patch_urlopen(self, raise_it)
        with self.assertRaises(RuntimeError) as ctx:
            ex.http_get("https://api.github.com/x", "t")
        msg = str(ctx.exception)
        self.assertIn("资源不存在", msg)
        self.assertNotIn("Error -3", msg)

    def test_graphql_error_body_is_decoded(self):
        import urllib.error

        raw = gzip.compress(b'{"message": "Bad credentials"}')

        class _ErrResp:
            def read(self):
                return raw

        err = urllib.error.HTTPError(
            "https://api.github.com/graphql", 401, "Unauthorized",
            {"Content-Encoding": "gzip"}, _ErrResp())

        def raise_it(req, timeout=None):
            raise err

        _patch_urlopen(self, raise_it)
        with self.assertRaises(RuntimeError) as ctx:
            ex.graphql_post("bad", "query { viewer { login } }")
        self.assertIn("Bad credentials", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
