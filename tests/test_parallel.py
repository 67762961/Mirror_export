# -*- coding: utf-8 -*-
"""有界并发原语 `parallel_map` 与全局限速闸门 `_RateGate`。

守的契约（改 `parallel_map` / `PARALLEL_WORKERS` / `_RateGate` 前先读）：

1. **结果顺序必须与输入一致**。按完成顺序收集会让 `commits.js` 跟改前不一样，
   「与改前逐字节比对」这条验收手段就失效了。
2. **中断要在 CANCEL_SLICE 量级内停**。这是 PR-1 建立的体验契约，并发后必须保住。
3. **单条失败不打断整体**：`fn` 抛异常时该位置留 `None`，其他条照常跑。
4. **进度上报与落盘都在主线程**。
5. **全局限速**：所有 worker 共用一个闸门，不是每处各限各的。
6. **`PARALLEL_WORKERS <= 1` 退化成串行**，调用方不用写两条路径。

全部离线，不联网。
"""

import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402


class _Base(unittest.TestCase):
    """每个用例还原并发参数与闸门，避免互相污染。"""

    def setUp(self):
        ex.reset_cancel()
        self._orig_workers = ex.PARALLEL_WORKERS
        self._orig_gate = ex._GATE
        self._orig_sleep = ex._sleep
        # 测试不真睡：闸门等待换成空转（但仍要能查中断）
        ex._sleep = lambda *_a, **_k: None
        ex._GATE = ex._RateGate(1000.0)   # 高限速，避免拖慢测试
        self.addCleanup(self._restore)

    def _restore(self):
        ex.PARALLEL_WORKERS = self._orig_workers
        ex._GATE = self._orig_gate
        ex._sleep = self._orig_sleep
        ex.reset_cancel()


class _RealSleepBase(_Base):
    """需要测「真的等了多久」的用例：不能把 `_sleep` 换成空转。

    `_RateGate` 内部就是调 `_sleep` 来实现等待的，换掉就等于把被测对象拆了。
    """

    def setUp(self):
        super().setUp()
        ex._sleep = self._orig_sleep   # 恢复真睡，覆盖掉父类的空转
        self.addCleanup(setattr, ex, "_sleep", self._orig_sleep)


class OrderTest(_Base):
    """结果顺序 = 输入顺序，即使完成顺序是乱的。"""

    def test_results_keep_input_order(self):
        ex.PARALLEL_WORKERS = 4
        # 故意让前面的慢、后面的快：完成顺序必然与输入顺序不同
        delays = {0: 0.12, 1: 0.09, 2: 0.06, 3: 0.03, 4: 0.0}

        def fn(i):
            time.sleep(delays.get(i, 0))
            return i * 10

        out = ex.parallel_map(fn, list(range(5)))
        self.assertEqual(out, [0, 10, 20, 30, 40],
                         "结果必须按输入顺序返回，不能按完成顺序")

    def test_duplicate_values_are_preserved(self):
        """输入里有重复值时不能去重——现网 commits 可能重复 sha。"""
        ex.PARALLEL_WORKERS = 3
        items = ["a", "b", "a", "c", "a"]
        out = ex.parallel_map(lambda x: x.upper(), items)
        self.assertEqual(out, ["A", "B", "A", "C", "A"])

    def test_on_done_receives_matching_index(self):
        """on_done 的 idx 必须指向正确的 item，否则进度 note 会张冠李戴。"""
        ex.PARALLEL_WORKERS = 4
        items = list(range(20))
        seen = {}

        def on_done(idx, item, result):
            seen[idx] = (item, result)

        ex.parallel_map(lambda x: x * 2, items, on_done=on_done)
        self.assertEqual(len(seen), 20)
        for idx, (item, result) in seen.items():
            self.assertEqual(item, idx)
            self.assertEqual(result, idx * 2)


class FailureIsolationTest(_Base):
    """单条失败不能拖垮整轮——现网这些循环本来就是「失败记 warn 继续」。"""

    def test_failed_item_leaves_none_and_others_succeed(self):
        ex.PARALLEL_WORKERS = 3

        def fn(i):
            if i == 2:
                raise RuntimeError("boom")
            return i

        out = ex.parallel_map(fn, [0, 1, 2, 3, 4])
        self.assertEqual(out[0], 0)
        self.assertEqual(out[1], 1)
        self.assertIsNone(out[2])
        self.assertEqual(out[3], 3)
        self.assertEqual(out[4], 4)

    def test_all_failing_does_not_hang(self):
        """全部失败也必须正常返回，不能卡在等结果上。"""
        ex.PARALLEL_WORKERS = 3

        def fn(_):
            raise RuntimeError("always")

        out = ex.parallel_map(fn, [1, 2, 3])
        self.assertEqual(out, [None, None, None])

    def test_http_error_is_captured_not_raised(self):
        """HTTPError 也要被兜住：现网 commit diff 失败就是这种情况。"""
        import urllib.error
        ex.PARALLEL_WORKERS = 3

        def fn(i):
            if i == 1:
                raise urllib.error.HTTPError("u", 404, "Not Found", {}, None)
            return i

        out = ex.parallel_map(fn, [0, 1, 2])
        self.assertEqual(out, [0, None, 2])


class SerialFallbackTest(_Base):
    """PARALLEL_WORKERS <= 1 时退化成串行，语义必须一致。"""

    def test_serial_mode_preserves_order_and_failures(self):
        ex.PARALLEL_WORKERS = 1

        def fn(i):
            if i == 1:
                raise RuntimeError("boom")
            return i * 3

        out = ex.parallel_map(fn, [0, 1, 2])
        self.assertEqual(out, [0, None, 6])

    def test_serial_mode_is_really_serial(self):
        """串行模式下同一时刻只能有一个任务在跑。"""
        ex.PARALLEL_WORKERS = 1
        active = {"now": 0, "max": 0}
        lock = threading.Lock()

        def fn(_):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.02)
            with lock:
                active["now"] -= 1
            return 1

        ex.parallel_map(fn, list(range(6)))
        self.assertEqual(active["max"], 1, "串行模式下不应有并发")

    def test_empty_input(self):
        self.assertEqual(ex.parallel_map(lambda x: x, []), [])


class CancelTest(_Base):
    """中断必须在 CANCEL_SLICE 量级内返回——这是 PR-1 的体验契约。"""

    def test_cancel_stops_quickly(self):
        ex.PARALLEL_WORKERS = 4
        # 闸门放行，但每个任务都很慢
        ex._GATE = ex._RateGate(1000.0)

        def slow(_):
            time.sleep(5)
            return 1

        def poke():
            time.sleep(0.12)
            ex.request_cancel()

        threading.Thread(target=poke, daemon=True).start()
        t0 = time.time()
        with self.assertRaises(ex.ExportCancelled):
            ex.parallel_map(slow, list(range(20)))
        elapsed = time.time() - t0
        self.assertLess(elapsed, 1.5,
                        f"中断用了 {elapsed:.2f}s，超过可接受范围")

    def test_cancel_before_start(self):
        ex.PARALLEL_WORKERS = 3
        ex.request_cancel()
        with self.assertRaises(ex.ExportCancelled):
            ex.parallel_map(lambda x: x, [1, 2, 3])

    def test_serial_mode_also_cancels(self):
        ex.PARALLEL_WORKERS = 1
        calls = {"n": 0}

        def fn(_):
            calls["n"] += 1
            if calls["n"] == 1:
                ex.request_cancel()
            return 1

        with self.assertRaises(ex.ExportCancelled):
            ex.parallel_map(fn, [1, 2, 3])
        self.assertEqual(calls["n"], 1, "第一个任务触发中断后不应继续")


class BoundedTest(_Base):
    """并发度必须真的有界，不能把全部任务一次丢进线程池。"""

    def test_never_exceeds_configured_workers(self):
        ex.PARALLEL_WORKERS = 3
        active = {"now": 0, "max": 0}
        lock = threading.Lock()

        def fn(_):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.03)
            with lock:
                active["now"] -= 1
            return 1

        ex.parallel_map(fn, list(range(15)))
        self.assertLessEqual(active["max"], 3,
                             f"并发度飙到 {active['max']}，超过上限 3")
        self.assertGreaterEqual(active["max"], 2, "没有真正并发起来")


class RateGateTest(_RealSleepBase):
    """全局限速闸门。这组必须用真 `_sleep`——被测对象就是「等了多久」。"""

    def test_gate_spaces_requests(self):
        """两个许可之间必须至少隔一个 min_interval。"""
        gate = ex._RateGate(10.0)      # 100ms 间隔
        t0 = time.time()
        gate.wait()
        gate.wait()
        gate.wait()
        elapsed = time.time() - t0
        # 第 1 次不等待，第 2、3 次各等约 100ms
        self.assertGreaterEqual(elapsed, 0.18, f"只用了 {elapsed:.3f}s，限速没生效")

    def test_pause_delays_everyone(self):
        """pause 之后下一个许可必须等到暂停结束——这是 429 全局降速的实现。"""
        gate = ex._RateGate(1000.0)
        gate.pause(0.15)
        t0 = time.time()
        gate.wait()
        elapsed = time.time() - t0
        self.assertGreaterEqual(elapsed, 0.10,
                                f"只等了 {elapsed:.3f}s，全局暂停没生效")

    def test_gate_is_shared_across_workers(self):
        """闸门必须是全局的：4 个 worker 共用同一个，而不是各建一个。"""
        ex.PARALLEL_WORKERS = 4
        gate = ex._RateGate(20.0)     # 50ms 间隔
        ex._GATE = gate
        stamps = []
        lock = threading.Lock()

        def fn(_):
            with lock:
                stamps.append(time.time())
            return 1

        t0 = time.time()
        ex.parallel_map(fn, list(range(8)))
        elapsed = time.time() - t0
        # 8 个请求、20 req/s → 至少 7*50ms = 350ms
        self.assertGreaterEqual(elapsed, 0.30,
                                f"8 个请求只用了 {elapsed:.3f}s，闸门没起作用")


class ProgressOnMainThreadTest(_Base):
    """进度上报必须在主线程：worker 里调 progress() 会与 stdout 竞争。"""

    def test_on_done_runs_on_main_thread(self):
        ex.PARALLEL_WORKERS = 4
        main_id = threading.get_ident()
        ids = []

        def on_done(_i, _item, _r):
            ids.append(threading.get_ident())

        ex.parallel_map(lambda x: x, list(range(10)), on_done=on_done)
        self.assertTrue(ids)
        self.assertTrue(all(i == main_id for i in ids),
                        "on_done 必须在主线程执行")

    def test_fn_is_not_called_on_main_thread(self):
        """真正干活的必须在 worker 里，否则并发没有意义。"""
        ex.PARALLEL_WORKERS = 4
        main_id = threading.get_ident()
        ids = []

        def fn(x):
            ids.append(threading.get_ident())
            return x

        ex.parallel_map(fn, list(range(10)))
        self.assertTrue(ids)
        self.assertTrue(all(i != main_id for i in ids),
                        "fn 不能在主线程执行，否则等于串行")


class DefaultsTest(_Base):
    """默认值本身也要钉住，改了要显式确认。"""

    def test_worker_count_is_six(self):
        self.assertEqual(ex.PARALLEL_WORKERS, 6)

    def test_rate_is_positive(self):
        self.assertGreater(ex.PARALLEL_RATE, 0)


if __name__ == "__main__":
    unittest.main()
