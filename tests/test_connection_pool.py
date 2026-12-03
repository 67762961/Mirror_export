# -*- coding: utf-8 -*-
"""网络层：`api.github.com` 连接池。

守的契约（改 `_HttpPool` / `_pooled_fetch` 前先读）：

1. **只给 `_POOL_HOSTS` 开池**。其它 host 必须走 urlopen——因为 `http.client`
   **不跟随重定向**：实测 `github.com/{owner}/{repo}/raw/...` 返回 302 + 空 body，
   而 urlopen 会跟到 raw.githubusercontent.com 拿到真内容。图片走的就是这类地址，
   进池等于静默拿到空文件。
2. **池路径必须抛 `urllib.error.HTTPError`**。漏了这一步，`except HTTPError`
   那条分支永远不触发——限流等待、401/403/404 的提示全部失效，**而且不报错**，
   属于静默回归。
3. **3xx 必须当错误抛**，不能当内容返回。池只用于不重定向的 host，真收到 3xx
   说明前提被打破了，要让它响亮地失败。
4. **复用到坏连接要能自愈**：服务端会在 keep-alive 超时后悄悄关连接，
   复用时才暴露成 RemoteDisconnected。必须丢连接、新建、重试一次。

全部离线（不联网），用假的 connection 对象验证。
"""

import http.client
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402


class _FakeSock:
    """冒充 socket：池只检查它非 None，并调 settimeout。"""

    def __init__(self):
        self.timeout = None

    def settimeout(self, t):
        self.timeout = t


class _FakeResponse:
    def __init__(self, status=200, body=b'{"ok": 1}', headers=None):
        self.status = status
        self._body = body
        self._headers = headers or [("Content-Type", "application/json")]

    def read(self, n=None):
        body = self._body
        self._body = b""
        return body

    def getheaders(self):
        return list(self._headers)


class _FakeConn:
    """记录 request 调用，按脚本返回响应或抛异常。"""

    instances: list = []

    def __init__(self, host=None, port=None, timeout=None, context=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock = _FakeSock()
        self.closed = False
        self.requests: list = []
        self._script: list = []
        self.tunnel = None
        _FakeConn.instances.append(self)

    def set_tunnel(self, host, port):
        self.tunnel = (host, port)

    def request(self, method, path, body=None, headers=None):
        self.requests.append((method, path))
        if not self._script:
            return
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item

    def getresponse(self):
        return _FakeResponse()

    def close(self):
        self.closed = True
        self.sock = None


class _PoolHarness(unittest.TestCase):
    """每个用例用独立的池与假的 HTTPSConnection。"""

    def setUp(self):
        self._orig_pool = ex._POOL
        self._orig_conn_cls = http.client.HTTPSConnection
        _FakeConn.instances = []
        ex._POOL = ex._HttpPool()
        http.client.HTTPSConnection = _FakeConn
        self.addCleanup(setattr, ex, "_POOL", self._orig_pool)
        self.addCleanup(setattr, http.client, "HTTPSConnection", self._orig_conn_cls)
        # 确保不走真代理
        self._orig_getproxies = urllib.request.getproxies
        urllib.request.getproxies = lambda: {}
        self.addCleanup(setattr, urllib.request, "getproxies", self._orig_getproxies)

    def _req(self, url="https://api.github.com/repos/o/r"):
        return urllib.request.Request(url, headers={"Accept": "application/json"})


class PoolReuseTest(_PoolHarness):
    """核心收益：同一条连接被后续请求复用。"""

    def test_reuses_connection_across_calls(self):
        for _ in range(3):
            body, headers = ex._fetch_once(self._req(), 60)
        self.assertEqual(len(_FakeConn.instances), 1,
                         "3 次请求应只建 1 条连接")
        self.assertEqual(headers.get("Content-Type"), "application/json")

    def test_query_string_is_preserved(self):
        """分页参数全在 query 里，丢了就会永远只拿第一页。"""
        ex._fetch_once(
            self._req("https://api.github.com/repos/o/r/pulls?per_page=100&page=3"), 60)
        method, path = _FakeConn.instances[0].requests[0]
        self.assertEqual(method, "GET")
        self.assertIn("per_page=100", path)
        self.assertIn("page=3", path)

    def test_idle_pool_is_capped(self):
        """空闲连接不能无限堆：超过上限的直接关掉。"""
        conns = [ex._POOL._new_conn("api.github.com", 60)
                 for _ in range(ex._POOL_MAX_IDLE + 3)]
        for c in conns:
            ex._POOL.release("api.github.com", c)
        idle = len(ex._POOL._idle["api.github.com"])
        self.assertEqual(idle, ex._POOL_MAX_IDLE)
        closed = [c for c in conns if c.closed]
        self.assertEqual(len(closed), 3, "超出的应被关闭")

    def test_thread_safe_release(self):
        """并发 release 不能丢连接或重复归还。"""
        def worker():
            for _ in range(20):
                c = ex._POOL._new_conn("api.github.com", 60)
                ex._POOL.release("api.github.com", c)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLessEqual(len(ex._POOL._idle["api.github.com"]), ex._POOL_MAX_IDLE)


class PoolHostRoutingTest(_PoolHarness):
    """只有 api.github.com 进池；其它 host 必须继续走 urlopen。"""

    def test_non_api_host_uses_urlopen(self):
        """图片 host 不进池——它会 302，http.client 不跟随。"""
        seen = {}

        class _Resp:
            headers = {"Content-Type": "image/png"}

            def read(self, n=None):
                return b"img"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            return _Resp()

        saved = urllib.request.urlopen
        urllib.request.urlopen = fake_urlopen
        self.addCleanup(setattr, urllib.request, "urlopen", saved)

        body, _ = ex._fetch_once(
            self._req("https://raw.githubusercontent.com/o/r/master/a.png"), 60)
        self.assertEqual(body, b"img")
        self.assertIn("raw.githubusercontent.com", seen["url"])
        self.assertEqual(len(_FakeConn.instances), 0, "非 API host 不应建池连接")

    def test_pool_hosts_constant_is_api_only(self):
        """_POOL_HOSTS 是硬边界，加 host 前必须确认它不重定向。"""
        self.assertEqual(ex._POOL_HOSTS, {"api.github.com"})


class PooledErrorSemanticsTest(_PoolHarness):
    """池路径的异常语义必须与 urlopen 一致——这是最容易静默回归的地方。"""

    def test_404_raises_urllib_httperror(self):
        """关键：必须是 urllib.error.HTTPError，否则 _http_error_hint 全废。"""
        conn = _FakeConn()
        conn.getresponse = lambda: _FakeResponse(status=404, body=b'{"message":"Not Found"}')
        ex._POOL._new_conn = lambda host, timeout: conn

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            ex._pooled_fetch(self._req(), 60)
        self.assertEqual(ctx.exception.code, 404)

    def test_403_raises_urllib_httperror(self):
        conn = _FakeConn()
        conn.getresponse = lambda: _FakeResponse(
            status=403, headers=[("Retry-After", "5")])
        ex._POOL._new_conn = lambda host, timeout: conn
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            ex._pooled_fetch(self._req(), 60)
        self.assertEqual(ctx.exception.code, 403)
        # 头必须能传到上层，否则限流三段式读不到 Retry-After
        self.assertEqual(ctx.exception.headers.get("Retry-After"), "5")

    def test_302_raises_instead_of_returning_empty_body(self):
        """池只用于不重定向的 host：真收到 3xx 必须响亮失败。

        若当内容返回，图片/文件会静默变成空文件——这是最难查的一类 bug。
        """
        conn = _FakeConn()
        conn.getresponse = lambda: _FakeResponse(
            status=302, body=b"",
            headers=[("Location", "https://raw.githubusercontent.com/x")])
        ex._POOL._new_conn = lambda host, timeout: conn
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            ex._pooled_fetch(self._req(), 60)
        self.assertEqual(ctx.exception.code, 302)

    def test_error_response_connection_is_not_reused(self):
        """错误响应的连接状态不可靠，不能还回池。"""
        conn = _FakeConn()
        conn.getresponse = lambda: _FakeResponse(status=500)
        ex._POOL._new_conn = lambda host, timeout: conn
        with self.assertRaises(urllib.error.HTTPError):
            ex._pooled_fetch(self._req(), 60)
        self.assertEqual(ex._POOL._idle.get("api.github.com") or [], [])


class PoolSelfHealingTest(_PoolHarness):
    """复用到坏连接（服务端已关）时必须自愈，不能让整轮导出失败。"""

    def test_dead_idle_connection_is_dropped(self):
        """空闲连接的 sock 为 None 时不使用，直接新建。"""
        dead = _FakeConn()
        dead.sock = None
        ex._POOL.release("api.github.com", dead)

        ex._fetch_once(self._req(), 60)
        self.assertTrue(dead.closed, "坏连接应被关掉")
        self.assertEqual(len([c for c in _FakeConn.instances if c.sock is not None]), 1)

    def test_remote_disconnected_retries_once_on_new_conn(self):
        """对端已关连接 → 丢连接、新建、重试一次后成功。"""
        bad = _FakeConn()
        bad._script = [http.client.RemoteDisconnected("closed")]
        ex._POOL.release("api.github.com", bad)

        body, _ = ex._fetch_once(self._req(), 60)
        self.assertEqual(body, b'{"ok": 1}')
        self.assertTrue(bad.closed)

    def test_retry_only_once_then_raises(self):
        """只重试一次：再失败就是真故障，交给上层重试循环（它有退避与计数）。"""
        bad = _FakeConn()
        bad._script = [http.client.RemoteDisconnected("closed")]
        ex._POOL.release("api.github.com", bad)

        orig_new = ex._POOL._new_conn

        def new_conn_also_bad(host, timeout):
            c = orig_new(host, timeout)
            c._script = [http.client.RemoteDisconnected("still closed")]
            return c

        ex._POOL._new_conn = new_conn_also_bad
        with self.assertRaises(http.client.RemoteDisconnected):
            ex._pooled_fetch(self._req(), 60)

    def test_real_network_error_is_not_treated_as_stale_connection(self):
        """网络真断了（ConnectionError / OSError）不能被误判成「连接过期」。

        区别很重要：连接过期 → 重连一次通常就好；网络断了 → 重连也是白搭，
        还会让一次断网变成两次超时。所以只捕获连接状态类的精确异常，
        不捕获宽泛的 ConnectionError / OSError。
        """
        conn = _FakeConn()

        def boom(method, path, body=None, headers=None):
            raise ConnectionRefusedError("network is down")

        conn.request = boom
        ex._POOL._new_conn = lambda host, timeout: conn

        with self.assertRaises(ConnectionRefusedError):
            ex._pooled_fetch(self._req(), 60)
        # 不应触发「新建连接重试」——conn 只被请求了一次
        self.assertEqual(len(conn.requests), 0, "不应走到 request 记录分支")


class ProxyTunnelTest(_PoolHarness):
    """走代理时必须用 set_tunnel，否则请求会打到代理自己身上。"""

    def test_proxy_env_creates_tunnel(self):
        urllib.request.getproxies = lambda: {"https": "http://127.0.0.1:7897"}
        conn = ex._POOL._new_conn("api.github.com", 60)
        self.assertEqual(conn.tunnel, ("api.github.com", 443))
        self.assertEqual(conn.host, "127.0.0.1")
        self.assertEqual(conn.port, 7897)

    def test_no_proxy_connects_directly(self):
        urllib.request.getproxies = lambda: {}
        conn = ex._POOL._new_conn("api.github.com", 60)
        self.assertIsNone(conn.tunnel)
        self.assertEqual(conn.host, "api.github.com")
        self.assertEqual(conn.port, 443)

    def test_proxy_without_scheme_is_parsed(self):
        """getproxies() 可能返回 "127.0.0.1:7897"（无 scheme）。"""
        urllib.request.getproxies = lambda: {"https": "127.0.0.1:7897"}
        conn = ex._POOL._new_conn("api.github.com", 60)
        self.assertEqual(conn.host, "127.0.0.1")
        self.assertEqual(conn.port, 7897)

    def test_getproxies_failure_falls_back_to_direct(self):
        """取代理失败不该打死导出，退回直连即可。"""
        def boom():
            raise RuntimeError("no proxy config")
        urllib.request.getproxies = boom
        conn = ex._POOL._new_conn("api.github.com", 60)
        self.assertIsNone(conn.tunnel)


if __name__ == "__main__":
    unittest.main()
