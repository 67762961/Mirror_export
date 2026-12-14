# -*- coding: utf-8 -*-
"""限流闸门的时钟基准、并发段挂死、连接泄漏、退出清理。

背景（PR-3 commit 4，三条都是「不报错但会静默出事」的缺陷）：

1. **P2-a 闸门用墙钟**：`_RateGate._next_at` 是一个「未来时刻」的绝对时间戳。
   用 `time.time()` 时，NTP 校时或用户手动改时间往回跳，`_next_at` 就停在
   「1 分钟后」，而 `delay = at - now` 一直是 60s——**整个池子被冻住**，
   6 个 worker 全卡在 `wait()` 里，导出看着像挂了（没有任何日志）。
   修法是改用 `time.monotonic()`，它只前进。

2. **P2-c 并发段挂死**：worker 里 `_GATE.wait()` 只接了 `ExportCancelled`，
   抛别的异常时这个 worker 静默死掉、`stop` 从未置位；而主循环的死亡检测被
   `stop.is_set()` 门控挡住 → 主线程永远等不到结果。这个坑的可怕之处是
   **完全没有输出**，用户只看到进度条不动。

3. **P2-b 连接泄漏**：`_pooled_fetch` 首个 `try` 只接 4 个精确的「连接过期」
   类型，其余异常（`ssl.SSLError` / `OSError` / 运行时错误）逃逸时连接既不
   归还也不关闭。长时间导出（几千个请求）会耗尽本地端口。

4. **P3-8 `atexit`**：`_HttpPool.close_all()` 写好了却没人调用，等于死代码。

全部离线，不联网。
"""

import atexit
import http.client
import queue
import ssl
import subprocess
import sys
import threading
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402


class _ClockBase(unittest.TestCase):
    def setUp(self):
        self._orig_time = ex.time.time
        self._orig_mono = ex.time.monotonic
        self._orig_sleep = ex._sleep
        ex._sleep = lambda *_a, **_k: None
        self.addCleanup(self._restore)

    def _restore(self):
        ex.time.time = self._orig_time
        ex.time.monotonic = self._orig_mono
        ex._sleep = self._orig_sleep


class RateGateClockTest(_ClockBase):
    """闸门只许读单调钟。"""

    def test_wait_does_not_read_wall_clock(self):
        """墙钟被彻底禁用时 `wait()` 仍要工作——这是「改回 time.time() 就红」的钉子。"""
        def boom():
            raise AssertionError("_RateGate.wait() 不许读 time.time()：墙钟回拨会冻住整个池子")

        ex.time.time = boom
        gate = ex._RateGate(1000.0)
        gate.wait()
        gate.wait()

    def test_pause_does_not_read_wall_clock(self):
        def boom():
            raise AssertionError("_RateGate.pause() 不许读 time.time()")

        ex.time.time = boom
        gate = ex._RateGate(1000.0)
        gate.pause(1.0)
        gate.wait()

    def test_backward_wall_clock_jump_does_not_freeze_gate(self):
        """模拟时钟回拨：`_next_at` 按墙钟算会变成「很久之后」，按单调钟则不受影响。

        这里直接验语义：把墙钟调到 1 小时前，闸门的下一次等待仍应≈min_interval
        而不是 1 小时。用真 `_sleep` 计时会拖慢测试，所以验 `_next_at` 与
        `monotonic()` 的差值。
        """
        gate = ex._RateGate(1000.0)     # 1ms 间隔
        gate.pause(0.5)                 # 暂停 0.5s
        ex.time.time = lambda: time.time() - 3600   # 墙钟回拨 1 小时
        # `_next_at` 必须落在单调钟的「0.5s 之内」，而不是墙钟的 1 小时后
        self.assertLess(abs(gate._next_at - ex.time.monotonic()), 1.0,
                        "_next_at 与单调钟相差过大，说明还在用墙钟")

    def test_rate_limit_wait_still_uses_epoch(self):
        """`_rate_limit_wait` 必须继续读墙钟：它要和 `X-RateLimit-Reset` 的 epoch 比。

        把它也改成单调钟是很容易顺手犯的错——那样「等多久」永远是错的。
        """
        src = Path(ex.__file__).read_text(encoding="utf-8")
        head = src.split("def _rate_limit_wait(", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("time.time()", head, "限流等待必须继续用墙钟 epoch")
        self.assertNotIn("time.monotonic()", head)


class _DeathShim:
    """让 `parallel_map` 建出来的**第一个**队列（任务队列）在取任务时炸掉。

    这是「worker 静默死掉、stop 从未置位」的最小复现：异常落在 worker 的
    `try/except queue.Empty` 之外，线程带着未处理异常退出。
    """

    Empty = queue.Empty

    def __init__(self):
        self.count = 0

    def Queue(self):  # noqa: N802 - 冒充 queue.Queue
        self.count += 1
        q = queue.Queue()
        if self.count == 1:
            def boom():
                raise RuntimeError("任务队列坏了")
            q.get_nowait = boom
        return q


class ParallelMapNoHangTest(unittest.TestCase):
    """并发段任何「worker 全死」的情形都不许让主线程永久等下去。"""

    def setUp(self):
        self._orig_workers = ex.PARALLEL_WORKERS
        self._orig_gate = ex._GATE
        self._orig_queue = ex.queue
        self._orig_sleep = ex._sleep
        # `test_all_workers_dead_without_stop_does_not_hang` 故意让 worker 线程
        # 带着未处理异常死掉，Python 会把 traceback 打到 stderr。用例本身是
        # 在验「主线程不挂死」，不需要这份噪音，装个 excepthook 收走。
        self._orig_hook = threading.excepthook
        threading.excepthook = lambda args: None
        ex._sleep = lambda *_a, **_k: None
        ex.PARALLEL_WORKERS = 2
        ex._GATE = ex._RateGate(1000.0)
        ex.reset_cancel()
        self.addCleanup(self._restore)

    def _restore(self):
        ex.PARALLEL_WORKERS = self._orig_workers
        ex._GATE = self._orig_gate
        ex.queue = self._orig_queue
        ex._sleep = self._orig_sleep
        threading.excepthook = self._orig_hook
        ex.reset_cancel()

    def _run_with_deadline(self, fn, items, seconds=5.0):
        """在子线程里跑 `parallel_map`，超时即判定挂死。"""
        box = {}

        def run():
            try:
                box["out"] = ex.parallel_map(fn, items)
            except BaseException as e:      # noqa: BLE001 - 记下来给断言看
                box["err"] = e

        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(seconds)
        self.assertFalse(t.is_alive(),
                         f"parallel_map 超过 {seconds}s 没返回：worker 全死了但主线程还在等")
        return box

    def test_all_workers_dead_without_stop_does_not_hang(self):
        """核心用例：worker 全死、`stop` 未置位 → 主线程必须自己退出。"""
        ex.queue = _DeathShim()
        box = self._run_with_deadline(lambda x: x, [1, 2, 3])
        self.assertNotIn("err", box, f"不该抛异常，实际: {box.get('err')!r}")
        self.assertEqual(box["out"], [None, None, None],
                         "没被处理的任务应留 None（与「单条失败」同语义）")

    def test_gate_exception_is_reported_not_swallowed(self):
        """闸门抛非 `ExportCancelled` 异常：该条记失败，其余条照常推进。

        修之前 worker 直接死掉——主线程既收不到结果也收不到错误。
        """
        calls = []

        class _BadGate:
            def wait(self):
                raise RuntimeError("闸门坏了")

            def pause(self, _s):
                pass

        ex._GATE = _BadGate()
        box = self._run_with_deadline(lambda x: calls.append(x) or x, [1, 2, 3])
        self.assertNotIn("err", box)
        self.assertEqual(box["out"], [None, None, None])
        # 闸门挂了，`fn` 一次都不该被调用
        self.assertEqual(calls, [])

    def test_gate_exception_still_returns_control_promptly(self):
        """即使闸门每条都炸，整轮也必须在一次 CANCEL_SLICE 量级内收尾。"""
        class _BadGate:
            def wait(self):
                raise ssl.SSLError("闸门炸了")

            def pause(self, _s):
                pass

        ex._GATE = _BadGate()
        t0 = time.time()
        out = ex.parallel_map(lambda x: x, list(range(6)))
        elapsed = time.time() - t0
        self.assertEqual(out, [None] * 6)
        self.assertLess(elapsed, 3.0, f"收尾用了 {elapsed:.2f}s，太慢")


class _FakeSock:
    def settimeout(self, _t):
        pass


class _FakeConn:
    def __init__(self):
        self.closed = False
        self.sock = _FakeSock()
        self.requests = []

    def request(self, method, path, body=None, headers=None):
        self.requests.append((method, path))

    def getresponse(self):
        raise AssertionError("不该走到这里")

    def close(self):
        self.closed = True
        self.sock = None


class PoolLeakTest(unittest.TestCase):
    """非白名单异常逃逸时，连接必须被 discard（关闭），不能泄漏。"""

    def setUp(self):
        self._orig_pool = ex._POOL
        ex._POOL = ex._HttpPool()
        self.addCleanup(setattr, ex, "_POOL", self._orig_pool)

    def _req(self):
        return urllib.request.Request("https://api.github.com/repos/o/r/pulls")

    def _assert_discarded(self, exc_type):
        conn = _FakeConn()

        def boom(method, path, body=None, headers=None):
            raise exc_type("坏了")

        conn.request = boom
        ex._POOL._new_conn = lambda host, timeout: conn
        with self.assertRaises(exc_type):
            ex._pooled_fetch(self._req(), 60)
        self.assertTrue(conn.closed, f"{exc_type.__name__} 逃逸时连接没被关闭（泄漏）")
        self.assertEqual(ex._POOL._idle.get("api.github.com") or [], [],
                         "坏连接不该进空闲池")

    def test_ssl_error_discards_connection(self):
        self._assert_discarded(ssl.SSLError)

    def test_os_error_discards_connection(self):
        self._assert_discarded(ConnectionResetError)

    def test_runtime_error_discards_connection(self):
        self._assert_discarded(RuntimeError)

    def test_new_conn_failure_also_discards(self):
        """`_new_conn` 自己抛错（代理挂了）时，旧连接同样不能留在池里。"""
        conn = _FakeConn()

        def stale(method, path, body=None, headers=None):
            raise http.client.RemoteDisconnected("closed")

        conn.request = stale
        ex._POOL.release("api.github.com", conn)

        def bad_new(host, timeout):
            raise ssl.SSLError("握手失败")

        ex._POOL._new_conn = bad_new
        with self.assertRaises(ssl.SSLError):
            ex._pooled_fetch(self._req(), 60)
        self.assertTrue(conn.closed, "旧连接没被关掉")


class AtexitTest(unittest.TestCase):
    """`_POOL.close_all()` 必须真的挂在退出钩子上，不能只是「写好了」。"""

    def test_close_all_is_registered(self):
        """用子进程做端到端验证：进程正常退出后，空闲连接必须真的被关掉。

        为什么不查 `atexit._ncallbacks()` / `unregister` 的返回值：3.11 里
        `_ncallbacks()` 是 C 实现，`unregister` 之后**计数不变**（实测），
        照那个写会得到一条永远失败的假断言。
        """
        script = (
            "import sys; sys.path.insert(0, r'%s')\n"
            "import export as ex\n"
            "class C:\n"
            "    def close(self):\n"
            "        print('CLOSED_ON_EXIT', flush=True)\n"
            "ex._POOL.release('api.github.com', C())\n"
            "print('BODY_DONE', flush=True)\n" % str(ROOT)
        )
        proc = subprocess.run([sys.executable, "-c", script],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-800:])
        self.assertIn("BODY_DONE", proc.stdout)
        self.assertIn("CLOSED_ON_EXIT", proc.stdout,
                      "进程退出时没有关闭空闲连接：close_all 没挂到 atexit")

    def test_close_all_closes_idle_connections(self):
        """钩子本身要有效：调一次之后空闲连接全关、池清空。"""
        orig = ex._POOL
        ex._POOL = ex._HttpPool()
        try:
            conns = [_FakeConn() for _ in range(3)]
            for c in conns:
                ex._POOL.release("api.github.com", c)
            ex._POOL.close_all()
            self.assertTrue(all(c.closed for c in conns))
            self.assertEqual(ex._POOL._idle, {})
        finally:
            ex._POOL = orig


if __name__ == "__main__":
    unittest.main()
