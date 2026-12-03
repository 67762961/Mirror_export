"""导出侧单测：协作式中断（export.py 的取消原语）。

直接用 Python 标准库 unittest 跑，不联网、不依赖 PyQt。
运行：PYTHONIOENCODING=utf-8 python -m unittest tests.test_export_cancel -v

这些用例守的是三条容易写坏的契约（详见 export.py 顶部注释与 AGENTS.md）：
1. 取消异常必须继承 BaseException —— 否则会被 25 处 `except Exception` 吞掉；
2. 检查点必须真的生效，长等待必须切片 —— 否则点了中断要干等几十秒；
3. 静默区内的中断被忽略，退出后恢复 —— 「写出数据」不能留半新半旧的包。
4. 在途请求必须可放弃 —— 卡在 recv 里时中断要立刻返回，不是等满 timeout=60。
"""
import io
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402


class CancelPrimitiveTest(unittest.TestCase):
    """取消标志与检查点的基本语义。"""

    def setUp(self):
        ex.reset_cancel()

    def tearDown(self):
        # 用完清理，别影响下一个用例
        ex.reset_cancel()

    def test_exception_is_base_exception_not_exception(self):
        """取消异常必须是 BaseException 且**不是** Exception。

        这是整个方案的地基：export.py 里有 25 处 `except Exception`
        （图片下载、release compare、PR 详情、分支 diff 全在内），
        继承 Exception 会被这些局部兜底吞成一条 [warn] 然后继续跑。
        """
        self.assertTrue(issubclass(ex.ExportCancelled, BaseException))
        self.assertFalse(issubclass(ex.ExportCancelled, Exception))

    def test_not_exception_so_local_handlers_cannot_swallow(self):
        """在一个真实存在的 `except Exception` 里抛取消，必须穿过去。"""
        caught_by_local = False
        try:
            try:
                raise ex.ExportCancelled("用户中断导出")
            except Exception:  # noqa: BLE001 - 模拟图片下载等处的局部兜底
                caught_by_local = True
        except ex.ExportCancelled:
            pass
        self.assertFalse(caught_by_local, "被 except Exception 吞掉了，中断会失效")

    def test_request_and_reset_flag(self):
        self.assertFalse(ex.cancel_requested())
        ex.request_cancel()
        self.assertTrue(ex.cancel_requested())
        ex.reset_cancel()
        self.assertFalse(ex.cancel_requested())

    def test_check_cancel_returns_when_not_requested(self):
        ex.check_cancel()  # 不该抛

    def test_check_cancel_raises_when_requested(self):
        ex.request_cancel()
        with self.assertRaises(ex.ExportCancelled):
            ex.check_cancel()


class CancellableSleepTest(unittest.TestCase):
    """长等待必须切片，否则限流等待 90s 期间按钮没反应。"""

    def setUp(self):
        ex.reset_cancel()

    def tearDown(self):
        ex.reset_cancel()

    def _poke_after(self, delay):
        def run():
            time.sleep(delay)
            ex.request_cancel()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    def test_sleep_aborted_within_slice(self):
        """_sleep(30) 应在 CANCEL_SLICE 量级内退出，而不是睡满 30 秒。"""
        self._poke_after(0.3)
        t0 = time.time()
        with self.assertRaises(ex.ExportCancelled):
            ex._sleep(30)
        elapsed = time.time() - t0
        self.assertLess(elapsed, 2.0, f"中断用了 {elapsed:.2f}s，切片没生效")
        self.assertGreater(elapsed, 0.2, "连一次切片都没等，请求时机不对")

    def test_sleep_returns_normally_when_not_cancelled(self):
        t0 = time.time()
        ex._sleep(0.05)
        self.assertLess(time.time() - t0, 1.0)

    def test_sleep_zero_is_noop(self):
        ex._sleep(0)
        ex._sleep(None)


class CancelBlockedTest(unittest.TestCase):
    """静默区：写出数据这类收尾段不能被中途打断。"""

    def setUp(self):
        ex.reset_cancel()

    def tearDown(self):
        ex.reset_cancel()

    def test_mute_suppresses_cancel(self):
        ex.request_cancel()
        with ex.cancel_blocked("单元测试"):
            # 静默期内：查询为假，检查点不抛
            self.assertFalse(ex.cancel_requested())
            ex.check_cancel()

    def test_restores_after_exit(self):
        ex.request_cancel()
        with ex.cancel_blocked("单元测试"):
            pass
        self.assertTrue(ex.cancel_requested())
        with self.assertRaises(ex.ExportCancelled):
            ex.check_cancel()

    def test_nested_mute(self):
        ex.request_cancel()
        with ex.cancel_blocked("外层"):
            with ex.cancel_blocked("内层"):
                self.assertFalse(ex.cancel_requested())
            # 内层退出后仍处于外层静默，不能提前恢复
            self.assertFalse(ex.cancel_requested())
        self.assertTrue(ex.cancel_requested())

    def test_depth_restored_on_exception(self):
        ex.request_cancel()
        with self.assertRaises(RuntimeError):
            with ex.cancel_blocked("异常路径"):
                raise RuntimeError("boom")
        # 即使静默区内抛异常，深度也必须归零，否则后续中断全部失效
        self.assertTrue(ex.cancel_requested())


class NetworkCheckpointTest(unittest.TestCase):
    """网络原语在发请求之前就能退出（桩掉 _fetch_once，不联网）。

    ⚠ mock 落点是 `_fetch_once` 而不是 `urlopen`：`api.github.com` 现在走连接池
    （见 `export._HttpPool`），patch urlopen 已经拦不到请求了。`_fetch_once` 是
    「一次完整请求」的 seam，池内池外都经过它。
    """

    def setUp(self):
        ex.reset_cancel()
        self._orig = ex._fetch_once

    def tearDown(self):
        ex._fetch_once = self._orig
        ex.reset_cancel()

    def _no_network(self, *args, **kwargs):
        raise AssertionError("已请求中断，不应真的发请求")

    def test_http_get_exits_before_request(self):
        ex._fetch_once = self._no_network
        ex.request_cancel()
        with self.assertRaises(ex.ExportCancelled):
            ex.http_get("https://api.github.com/repos/x/y", None)

    def test_graphql_post_exits_before_request(self):
        ex._fetch_once = self._no_network
        ex.request_cancel()
        with self.assertRaises(ex.ExportCancelled):
            ex.graphql_post("token", "query { viewer { login } }")

    def test_fetch_image_bytes_exits_before_request(self):
        # 图片不走连接池，仍然 patch urlopen
        urllib.request.urlopen = self._no_network
        ex.request_cancel()
        with self.assertRaises(ex.ExportCancelled):
            ex.fetch_image_bytes("https://example.com/a.png", None, 1024)


class AssetIndexOnCancelTest(unittest.TestCase):
    """图片下载被中断时，已下好的图必须落盘，否则下一轮全部重下。"""

    def setUp(self):
        import tempfile

        ex.reset_cancel()
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        self._orig = ex.http_get

    def tearDown(self):
        ex.http_get = self._orig
        ex.reset_cancel()
        self.tmp.cleanup()

    def test_index_saved_when_cancelled_midway(self):
        ex.request_cancel()  # 一进循环就命中检查点

        def fake_http_get(url, token, **kwargs):
            raise AssertionError("已请求中断，不应真的下载")

        ex.http_get = fake_http_get
        tree = [
            {"path": "docs/a.png", "type": "blob", "sha": "a" * 40, "size": 100,
             "url": "https://api.github.com/x/a"},
            {"path": "docs/b.png", "type": "blob", "sha": "b" * 40, "size": 100,
             "url": "https://api.github.com/x/b"},
        ]
        with self.assertRaises(ex.ExportCancelled):
            ex.download_repo_images("o/r", "t", tree, self.out, stage="")
        # 关键：索引文件仍然被写出（哪怕一条没下成），证明 finally 生效
        self.assertTrue((self.out / "assets" / ".index.json").exists())


class AbandonableIOTest(unittest.TestCase):
    """`_io_call`：卡在 IO 里时中断必须**立刻**返回，而不是等满 timeout。

    这组用例守的是「响应延迟」这条体验契约：60s 超时是服务端的兜底，不是用户的
    等待上限。实现方式是「IO 扔子线程 + 主线程可放弃地等」，所以这里既验延迟，
    也要验「不中断时行为不变」和「异常仍原样透传」——三者缺一就会引入回归。
    """

    def setUp(self):
        ex.reset_cancel()
        self._orig_urlopen = urllib.request.urlopen
        self._orig_fetch_once = ex._fetch_once

    def tearDown(self):
        urllib.request.urlopen = self._orig_urlopen
        ex._fetch_once = self._orig_fetch_once
        ex.reset_cancel()

    def _poke_after(self, delay):
        def run():
            time.sleep(delay)
            ex.request_cancel()

        threading.Thread(target=run, daemon=True).start()

    def test_returns_immediately_when_stuck(self):
        """IO 卡 30 秒时点中断，应在 CANCEL_SLICE 量级内返回（不是几十秒）。"""

        def stuck():
            time.sleep(30)

        self._poke_after(0.1)
        t0 = time.time()
        with self.assertRaises(ex.ExportCancelled):
            ex._io_call(stuck, "stuck")
        elapsed = time.time() - t0
        self.assertLess(elapsed, 1.5, f"中断用了 {elapsed:.2f}s，可放弃通道没生效")

    def test_returns_value_normally(self):
        """不中断时，返回值必须原样带回主线程。"""
        self.assertEqual(ex._io_call(lambda: {"ok": 1}), {"ok": 1})

    def test_exception_passed_through(self):
        """子线程里的异常必须原样抛回主线程——上层 except HTTPError 才能兜住。"""

        class Boom(RuntimeError):
            pass

        def fail():
            raise Boom("x")

        with self.assertRaises(Boom):
            ex._io_call(fail, "fail")

    def test_http_error_type_preserved(self):
        """HTTPError 的类型与状态码都要保真，不能被包成别的异常。"""

        def raise_http():
            raise urllib.error.HTTPError(
                "https://api.github.com/x", 404, "Not Found", {}, io.BytesIO(b"")
            )

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            ex._io_call(raise_http, "err")
        self.assertEqual(ctx.exception.code, 404)

    def test_does_not_wait_when_not_cancelled(self):
        """不中断时不能"提前返回"：慢 IO 该等多久还是等多久。"""
        t0 = time.time()
        ex._io_call(lambda: time.sleep(0.4), "slow")
        self.assertGreaterEqual(time.time() - t0, 0.4)

    def test_http_get_abandoned_while_waiting(self):
        """http_get 卡在响应上时，中断也要立刻返回（不是等 60s）。"""

        def stuck_open(*args, **kwargs):
            time.sleep(30)

        # api.github.com 走连接池 → 落点是 _fetch_once
        ex._fetch_once = stuck_open
        self._poke_after(0.1)
        t0 = time.time()
        with self.assertRaises(ex.ExportCancelled):
            ex.http_get("https://api.github.com/repos/x/y", None)
        self.assertLess(time.time() - t0, 1.5)

    def test_fetch_image_abandoned_while_waiting(self):
        """图片下载卡在 CDN 上时同样立刻返回。"""

        def stuck_open(*args, **kwargs):
            time.sleep(30)

        urllib.request.urlopen = stuck_open
        self._poke_after(0.1)
        t0 = time.time()
        with self.assertRaises(ex.ExportCancelled):
            ex.fetch_image_bytes("https://example.com/a.png", None, 1024)
        self.assertLess(time.time() - t0, 1.5)

    def test_graphql_abandoned_while_waiting(self):
        """GraphQL 调用卡住时同样立刻返回。"""

        def stuck_open(*args, **kwargs):
            time.sleep(30)

        # graphql 也打 api.github.com → 落点同样是 _fetch_once
        ex._fetch_once = stuck_open
        self._poke_after(0.1)
        t0 = time.time()
        with self.assertRaises(ex.ExportCancelled):
            ex.graphql_post("t", "query { viewer { login } }")
        self.assertLess(time.time() - t0, 1.5)

    def test_abandoned_worker_is_daemon(self):
        """被放弃的子线程必须是 daemon，否则程序退不掉。"""
        seen = {}

        def record():
            seen["daemon"] = threading.current_thread().daemon

        ex._io_call(record, "rec")
        self.assertTrue(seen.get("daemon"), "IO 子线程不是 daemon，会挡住退出")


if __name__ == "__main__":
    unittest.main()
