#!/usr/bin/env python3
"""
GitHub 只读镜像导出器
在外网机器上运行：拉取 PR / Issue / Commit / Tag / 文件树，生成可拷贝到内网的静态站点。

用法（外网）:
  1. 安装 Python 3.8+（无需 pip 依赖）
  2. 设置 Token:
       Windows PowerShell:  $env:GITHUB_TOKEN = "ghp_xxx"
       CMD:                 set GITHUB_TOKEN=ghp_xxx
     Token 需要 repo 权限（私有库）或 public_repo（公开库）
  3. 运行:
       python export.py
       python export.py --repo owner/name
       python export.py --repo owner/name --out gh-mirror
  4. 把输出目录整个拷到 U 盘，进内网后双击 index.html
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import gzip
import hashlib
import http.client
import io
import json
import os
import queue
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone
from pathlib import Path

# 版本号**唯一来源**。User-Agent 与 exe 的文件版本资源都从它读，
# 不要再在别处手写一份（历史上 User-Agent 就停在 1.0 没跟上，发版时
# 无法从 exe 属性或网络请求判断「这是哪个版本」）。
VERSION = "1.3.0"

API = "https://api.github.com"
MAX_RETRIES = 3
BACKOFF = 2.0

# 限流单次等待上限。Reset 可能在一小时后，但一次睡满一小时会让「中断」与
# 「重试一次看看」双双失效（`_sleep` 虽可切中断，用户看到的仍是「卡住不动」）。
RATE_LIMIT_NAP_MAX = 90.0

# 轮询取消标志的粒度：所有「本来要睡一会儿」的地方都按这个切片，
# 保证限流等待（最长 90s）与退避重试都能被中断打断。
CANCEL_SLICE = 0.2

# release compare 单轮最多保留多少条 commit（与分支 compare 的裁剪口径保持独立可调）
RELEASE_COMPARE_MAX_COMMITS = 100

# release compare 单轮最多保留多少个变更文件。切片与「是否截断」必须用同一个
# 常量：两处各写一个字面量 200 时，改了切片忘了判据，就会出现「显示 200 条
# 却说不 truncated」或反过来的静默不一致。
RELEASE_COMPARE_MAX_FILES = 200

BINARY_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tif", ".tiff",
    ".pdf", ".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".dat", ".mat", ".fig",
    ".mp3", ".mp4", ".wav", ".avi", ".mov", ".wmv",
    ".xlsx", ".xls", ".xlsm", ".docx", ".doc", ".pptx", ".ppt",
    ".ttf", ".otf", ".woff", ".woff2", ".eot",
    ".class", ".jar", ".pyc", ".pyo", ".o", ".a", ".lib",
    # 数据 / 模型 / 音视频 / 其它二进制：漏一个就会按 UTF-8 读成乱码塞进
    # contents，既浪费配额又让查看器显示一屏替换符。这里只追加、不重排、不删。
    ".parquet", ".feather", ".arrow", ".orc", ".avro", ".h5", ".hdf5",
    ".npy", ".npz", ".pkl", ".pickle", ".joblib", ".onnx", ".pt", ".pth",
    ".ckpt", ".safetensors", ".pb", ".tflite", ".msgpack", ".sqlite",
    ".sqlite3", ".db", ".mdb", ".iso", ".img", ".dmg", ".msi", ".deb",
    ".rpm", ".apk", ".aab", ".ipa", ".wasm", ".flac", ".aac", ".ogg",
    ".opus", ".m4a", ".mkv", ".flv", ".m4v", ".webm", ".psd", ".ai",
    ".eps", ".sketch", ".blend", ".fbx", ".obj", ".stl", ".glb", ".gltf",
}

SKIP_DIR_PREFIX = (".git/", "node_modules/", ".venv/", "__pycache__/")


# stdout 的写锁：并发段（`parallel_map` 的多个 worker）会各自打日志，
# 而 `print` 内部是「多次 write」，两个线程交错时会把两行切开，
# 甚至把 `__PROGRESS__{json}` 机器行撕成两半——GUI 侧解析失败就丢掉这一帧。
_PRINT_LOCK = threading.Lock()


def _safe_print(msg: str) -> None:
    """往 stdout 写一行，**编码失败不抛**，且整行原子输出。

    中文 Windows 的控制台编码是 GBK，遇到 GBK 里没有的字符（`↳`、emoji、
    别的 CJK 扩展字符）时 `print` 会抛 UnicodeEncodeError，把整轮导出/检查
    打成 traceback。而这些字符有两个来源：我们自己写的装饰符（如检查报告的
    `↳`），以及**上游可控文本**（commit message / PR 标题里带的 emoji）。
    因此这里统一兜底：编码失败时按目标编码替换成 `?` 再输出，绝不让一行日志
    崩掉整个流程。GUI 侧的 stdout 是 UTF-8 管道，不会走到这个分支。

    加锁是为了并发段：锁的粒度是「整行」，调用方不需要自己再锁。
    """
    with _PRINT_LOCK:
        try:
            print(msg, flush=True)
        except UnicodeEncodeError:
            enc = getattr(sys.stdout, "encoding", None) or "utf-8"
            print(msg.encode(enc, errors="replace").decode(enc, errors="replace"),
                  flush=True)


def log(msg: str) -> None:
    """把一行输出到 stdout（编码兜底 + 整行原子，见 `_safe_print`）。"""
    _safe_print(msg)


# --- 协作式中断 ---
# 「中断导出」不是强杀线程：界面置位下面的 Event，导出核心在**检查点**主动退出。
# 强杀（threading.Thread 没有官方 kill）会让文件写到一半，本项目宁可多等一次在途请求。
#
# 三条硬约束（改任何检查点前先核对，已同步写进 AGENTS.md）：
#   1. 取消异常必须继承 BaseException：本文件里有 25 处 `except Exception`（图片下载、
#      release compare、PR 详情、分支 diff 全在内），继承 Exception 会被这些局部兜底
#      吞成一条 [warn] 然后继续跑——用户点了中断，进度条却不停。
#   2. 检查点必须放在循环体内所有 `continue` 之前，与进度上报同一条纪律。
#   3. 长等待一律走 `_sleep()`，禁止直接 `time.sleep`：限流等待最长 90s，不切片就等于
#      这 90s 内按钮没反应。
_CANCEL = threading.Event()
# 静默区计数：>0 时 check_cancel() 直接返回（用于「写出数据」这类不可打断的收尾段）
_CANCEL_MUTE = {"depth": 0}


class ExportCancelled(BaseException):
    """用户中断导出。

    **必须**继承 BaseException（不是 Exception）：见上面第 1 条约束。
    只允许在 `ui/window.py` 的工作线程里收尾，导出核心内部不得捕获。
    """


def request_cancel() -> None:
    """请求中断当前导出（界面「中断导出」按钮 / 关闭窗口时调用）。"""
    _CANCEL.set()


def reset_cancel() -> None:
    """清除中断请求。`export()` 入口调用；同一进程内连续导出时必须重置。"""
    _CANCEL.clear()


def cancel_requested() -> bool:
    """是否已请求中断（静默区内恒为 False，让收尾段能跑完）。"""
    if _CANCEL_MUTE["depth"] > 0:
        return False
    return _CANCEL.is_set()


def check_cancel() -> None:
    """检查点：已请求中断则抛 ExportCancelled，否则立即返回（纳秒级，不必节流）。"""
    if cancel_requested():
        raise ExportCancelled("用户中断导出")


@contextlib.contextmanager
def cancel_blocked(reason: str = ""):
    """静默区：期间的中断请求被忽略，退出时若确有请求则提示一句。

    目前只包「写出数据 + manifest + 总览登记」：这段逐个写 data/*.js，中途断开会留下
    「部分 js 是新的、部分还是旧的」的混合包（不损坏，但会让人误判导出结果）。
    整段只有几秒，用户感知不到延迟。
    """
    _CANCEL_MUTE["depth"] += 1
    try:
        yield
    finally:
        _CANCEL_MUTE["depth"] -= 1
    # 静默期收到的中断不能装作没发生：数据已完整写出，如实告知后正常收尾
    if _CANCEL.is_set():
        log(f"  [warn] 中断请求在{reason or '收尾阶段'}被忽略（数据已完整写出）")


def _sleep(seconds: float) -> None:
    """可中断睡眠：按 CANCEL_SLICE 切片，每片先查中断。

    直接替换 `time.sleep`：限流等待（最长 90s）与退避重试都要能被打断，
    否则点了中断要干等几十秒。
    """
    remaining = float(seconds or 0)
    while remaining > 0:
        check_cancel()
        chunk = CANCEL_SLICE if remaining > CANCEL_SLICE else remaining
        time.sleep(chunk)
        remaining -= chunk
    # 最后一个切片期间收到的中断也要生效
    check_cancel()


def _io_call(fn, what: str = ""):
    """在 daemon 子线程里执行一次网络 IO；主线程只做**可放弃的等待**。

    为什么需要这一层（实测结论，别试回头路）：`urlopen` 与 `resp.read()` 的阻塞发生在
    C 层的 recv 里，Python 线程无法从外部打断它。Windows 上实测 `shutdown()` / `close()` /
    事后 `settimeout()` / `SOCKET.detach()` / `SO_LINGER{RST}` 五种手段**都无法**让阻塞中的
    recv 提前返回；唯一有效的 `ctypes.windll.ws2_32.closesocket(fd)` 会在 Python 记账之外
    硬关句柄，fd 立刻被回收复用、能误关掉别的连接，属于不可接受的隐雷。

    所以改成：真正阻塞的那段扔进子线程，主线程按 CANCEL_SLICE 步进等待，一旦收到中断就
    直接放弃这次等待并抛 ExportCancelled——实测从置位到返回 0.001s（此前最坏 60s）。

    被放弃的子线程是 daemon：它最多再阻塞到 `timeout` 满（60s）后自己抛超时退出，
    不阻塞程序退出；它只把结果放进局部 `box`，主线程已经不再读，**不会写坏任何文件**
    （导出全程只有一个写者，落盘永远在主线程）。

    ⚠ 放弃的是「客户端等待」，发出去的请求收不回来：GitHub 那边照样处理、照样扣配额。
    """
    box: dict = {}
    done = threading.Event()

    def runner() -> None:
        try:
            box["value"] = fn()
        except BaseException as e:  # noqa: BLE001 - 子线程里的异常要原样带回主线程
            box["error"] = e
        finally:
            done.set()

    threading.Thread(target=runner, daemon=True, name=f"io:{what}"[:40]).start()
    while not done.wait(CANCEL_SLICE):
        check_cancel()   # 命中即抛，绝不等这次 IO 返回
    if "error" in box:
        raise box["error"]   # HTTPError / URLError 原样抛回，上层 except 分支不用改
    return box["value"]


# --- 有界并发 ---
# 为什么需要：现在 872 次请求全程串行，其中 664 次是「每条 commit 打一次
# /commits/{sha}」。实测单次 675ms，串行跑完 664 次约 7.5 分钟。
#
# 但**裸并发会比串行更慢**（实测两轮结论相反，原因就是限流）：
#
#   第一轮：串行 38.5s vs 4 路并发 1.9s    → 20 倍加速
#   第二轮：串行 6.5s  vs 4 路并发 15.8s   → 慢 2.4 倍
#
# 差别只在第二轮触发了 429，而「每个线程各自退避」等于 6 个线程轮流撞墙。
# 所以并发必须配三件事，缺一不可：
#   1. **有界并发**（不是把全部任务一次丢进线程池）
#   2. **全局限速**（所有请求共用一个速率上限，不是每处各限各的）
#   3. **429 全局降速**（任一线程撞墙 → 整个池子一起停，不是各自重试）

# 同时在路上几个请求。官方上限 100、但推荐串行；实测 4 路在冷启动时会撞 429，
# 6 是保守档。想更快可调到 8，但撞限流的概率会上升。
PARALLEL_WORKERS = 6

# 全局令牌桶：每秒最多发几个请求。实测串行是 1.5 req/s，8 是保守的 5 倍。
PARALLEL_RATE = 8.0


class _RateGate:
    """全局限速闸门：所有并发 worker 共用，保证整体不超过 N 请求/秒。

    与 `_rate_limit_wait` 的分工：那个处理**服务端告知的**限流（Retry-After /
    Reset），这里处理**客户端自救**（主动控制发送速率，尽量别去撞）。

    ⚠ 时间基准必须是 `time.monotonic()`，**不能**用 `time.time()`：`_next_at` 是
    一个「未来时刻」的绝对时间戳，用墙钟的话，NTP 校时或用户手动改时间往回跳
    1 分钟，`_next_at` 就停在「1 分钟后」，而 `delay = at - now` 一直是 60s——
    **整个池子被冻住**（6 个 worker 全卡在 `wait()` 里，导出看着像挂了）。
    单调钟只会前进，`_next_at` 的语义（「相对于现在多久之后」）才成立。
    `_next_at` 初值 0.0 对单调钟同样成立（开机计时总是 > 0）。

    注意 `_rate_limit_wait()` 里的 `int(time.time())` **不能**跟着改：那是拿去和
    服务端 `X-RateLimit-Reset`（Unix epoch 秒）比大小的，换单调钟就永远对不上。
    """

    def __init__(self, rate: float) -> None:
        self._min_interval = 1.0 / max(rate, 0.1)
        self._next_at = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        """取一个发送许可；不够就按可中断方式等待。"""
        with self._lock:
            now = time.monotonic()
            at = max(now, self._next_at)
            self._next_at = at + self._min_interval
            delay = at - now
        if delay > 0:
            _sleep(delay)

    def pause(self, seconds: float) -> None:
        """全局暂停：让**所有** worker 一起停，而不是各自重试。

        这是「裸并发比串行更慢」那个坑的正解：单线程退避 = 其它线程继续撞墙。

        ⚠ 定义处不会自动生效：生产接入点是 `_rate_limit_backoff()`（`http_get`
        的 403/429 与 `remaining == 0`、`graphql_post` 的 403/429，共 3 处）。
        分散写 `_GATE.pause()` 早晚漏一处，而漏了**不报错**，只是静默退回
        「各自退避」。
        """
        with self._lock:
            self._next_at = max(self._next_at, time.monotonic() + max(0.0, seconds))


_GATE = _RateGate(PARALLEL_RATE)


def _rate_limit_backoff(wait: float) -> None:
    """限流等待：先让**整个池子**一起停，再睡当前线程。

    为什么要这一层而不是各处直接 `_GATE.pause(); _sleep()`：
      1. `pause` 与 `_sleep` 必须用**同一个**截断值。分散写会出现「闸门停 90s、
         当前线程睡 3600s」这种半吊子状态；而且 3 处各写一遍，早晚漏一处——
         漏了不报错，只是静默退回「各自退避」。
      2. 「单次等待 ≤ `RATE_LIMIT_NAP_MAX`」这条不变式收在唯一出口，日志文案
         与实际睡眠不会再对不上。

    ⚠ 覆盖范围是「后续取号」：已经通过 `_GATE.wait()`、正在路上的请求照样
    发出去。`_GATE.wait()` 在 `parallel_map` 的任务循环里，不在 `http_get`
    里，改成「发请求前再取一次号」会翻倍消耗令牌、改变已验证的 8 req/s 语义。

    为什么不写在 `_rate_limit_wait()` 里：那是纯函数，`tests/test_rate_limit.py`
    直接调用它 20+ 次；写全局副作用会让「算多久」和「真的停」耦合。
    """
    nap = min(max(float(wait or 0.0), 0.0), RATE_LIMIT_NAP_MAX)
    _GATE.pause(nap)
    _sleep(nap)


def parallel_map(fn, items, what: str = "", on_done=None):
    """对 `items` 做**有界并发**，保持结果顺序，中断可立即退出。

    设计约束（每一条都有对应测试）：

    1. **结果顺序必须与 `items` 一致**。按完成顺序收集会让 `commits.js` 的顺序
       跟改前不一样——内容虽然相同，但「与改前逐字节比对」这个验收手段就失效了，
       而且 diff 阅读会变得难以理解。
    2. **中断要在 CANCEL_SLICE 量级内停**。主线程自己消费结果队列，每片都查中断；
       命中即抛，不等在途 worker。worker 是 daemon，最多跑完当前请求自灭。
    3. **单条失败不打断整体**。`fn` 抛异常时该位置留 `None`，由调用方决定怎么处理
       （现网这些循环本来就是「失败记一条 warn 然后继续」）。
    4. **进度上报在主线程做**。`on_done(i, item, result)` 由主线程调用，保证
       `progress()` 不会与 worker 竞争 stdout。
    5. **落盘永远在主线程**。`fn` 只负责「拿数据」，不写文件。

    `PARALLEL_WORKERS <= 1` 时退化成串行语义（同样可中断），调用方不用写两条路径。
    """
    total = len(items)
    if total == 0:
        return []

    if PARALLEL_WORKERS <= 1:
        out = []
        for i, item in enumerate(items):
            check_cancel()
            try:
                result = fn(item)
            except ExportCancelled:
                raise
            except Exception as e:  # noqa: BLE001 - 单条失败不能拖垮整轮
                log(f"  [warn] {what} 第 {i + 1}/{total} 条失败: {e}")
                result = None
            out.append(result)
            if on_done is not None:
                on_done(i, item, result)
        return out

    results: list = [None] * total
    tasks: queue.Queue = queue.Queue()
    for i, item in enumerate(items):
        tasks.put((i, item))

    finished: queue.Queue = queue.Queue()
    stop = threading.Event()
    # 已完成计数用锁保护：worker 只往队列里塞，主线程负责累加
    counter = {"done": 0}

    def worker() -> None:
        while not stop.is_set():
            try:
                idx, item = tasks.get_nowait()
            except queue.Empty:
                return
            if stop.is_set():
                return
            try:
                _GATE.wait()          # 全局限速：所有 worker 共用一个闸门
            except ExportCancelled:
                stop.set()
                return
            except BaseException as e:  # noqa: BLE001 - 闸门自身出错也必须让主线程知道
                # 以前只接 ExportCancelled：闸门抛别的异常（`_sleep` 里被中断之外的
                # 任何错误、`time.monotonic()` 被 patch 成坏值等）会让这个 worker
                # **静默死掉**，而 `stop` 从未置位 → 主线程的死亡检测被
                # `stop.is_set()` 挡住 → 永远等不到结果，整轮导出挂死（没有任何日志）。
                # 这里把异常带回主线程记 warn，再继续取下一个任务（`continue`
                # 而不是 `return`），其余 worker 还能推进。
                finished.put((idx, None, e))
                continue
            try:
                finished.put((idx, fn(item), None))
            except ExportCancelled:
                stop.set()
                return
            except BaseException as e:  # noqa: BLE001 - 原样带回主线程
                finished.put((idx, None, e))

    workers = [
        threading.Thread(target=worker, daemon=True, name=f"par:{what}"[:40])
        for _ in range(min(PARALLEL_WORKERS, total))
    ]
    for w in workers:
        w.start()

    try:
        while counter["done"] < total:
            check_cancel()   # 主线程每轮都查中断：这是「200ms 内停」的来源
            try:
                idx, result, err = finished.get(timeout=CANCEL_SLICE)
            except queue.Empty:
                # 没有新结果不是异常：继续查中断，别死等
                #
                # ⚠ **不加 `stop.is_set()` 门控**：worker 因闸门异常死掉时 stop
                # 从未置位，加了门控就永远检测不到「全部 worker 已死」，主线程挂死。
                # 反过来「stop 已置位但还有 worker 活着」也不需要在这里 break——
                # `stop` 只在中止路径上置位，那时要么 `check_cancel()` 已经抛出去，
                # 要么 worker 正在收尾，继续转圈查中断才是对的。
                if not any(w.is_alive() for w in workers):
                    break
                continue
            results[idx] = result
            counter["done"] += 1
            if err is not None:
                log(f"  [warn] {what} 第 {idx + 1}/{total} 条失败: {err}")
            if on_done is not None:
                on_done(idx, items[idx], result if err is None else None)
    except ExportCancelled:
        stop.set()
        raise
    finally:
        stop.set()
    return results


def _fetch_once(req, timeout: float):
    """单次 HTTP GET/POST：连接 + 读完正文，整体作为一次可放弃 IO。

    `api.github.com` 走连接池（见 `_HttpPool`），其它 host 保持 urlopen 行为。
    分流的理由只有一个：**`http.client` 不跟随重定向**。
    """
    host = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
    if host in _POOL_HOSTS:
        return _pooled_fetch(req, timeout)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), dict(resp.headers)


# --- 连接复用 ---
# 为什么需要：`urllib.request.urlopen` 每次调用都新建 TCP + TLS 连接；走本地代理时
# 还要重新发一次 `CONNECT` 隧道。实测（代理场景 127.0.0.1:7897，各 20 次取中位）：
#
#   每次新建连接  234 ms/请求
#   复用同一连接   97 ms/请求      → 省 137 ms/请求
#
# 872 次请求的包约省 2 分钟；PR-2 开并发后连接被多个 worker 共享，收益还会放大。
#
# ⚠ **只对 `_POOL_HOSTS` 开池**，理由见 `_pooled_fetch` 的注释。
_POOL_HOSTS = {"api.github.com"}

# 每个 host 最多留几条空闲连接。PR-2 的 6 路并发下 8 条够用且不至于把句柄耗光。
_POOL_MAX_IDLE = 8


class _HttpPool:
    """按 host 复用的 HTTPS 连接池（线程安全）。

    设计取舍：

    1. **只缓存空闲连接，不限制在途数量**。并发上限是 PR-2 的事（`_ParallelMap`），
       这里只解决「同一条连接能不能被下一次请求用上」。
    2. **连接一律假定可能是坏的**。服务端会在 keep-alive 超时后悄悄关连接，
       复用时才暴露成 `RemoteDisconnected` / `BadStatusLine`。`_pooled_fetch` 遇到
       这类异常会丢连接、新建一条、重试一次——**只重试一次**，避免掩盖真故障。
    3. **不缓存 TLS 上下文之外的状态**。代理配置在每次建连时现取，用户中途改
       环境变量也能生效。
    """

    def __init__(self) -> None:
        self._idle: dict[str, list] = {}
        self._lock = threading.Lock()

    def _proxy_for(self, host: str) -> tuple[str, int] | None:
        """取该 host 该走的代理；不走代理返回 None。

        用 `urllib.request.getproxies()` 而不是直接读环境变量：它同时认
        `https_proxy` / `HTTPS_PROXY` / 系统代理设置，与 urlopen 的行为一致。
        """
        try:
            proxies = urllib.request.getproxies()
        except Exception:  # noqa: BLE001 - 取代理失败不该打死导出
            return None
        raw = proxies.get("https") or proxies.get("http") or ""
        if not raw:
            return None
        # getproxies() 返回的可能是 "127.0.0.1:7897" 或 "http://127.0.0.1:7897"
        parsed = urllib.parse.urlparse(raw if "://" in raw else f"http://{raw}")
        if not parsed.hostname:
            return None
        return parsed.hostname, int(parsed.port or 8080)

    def _new_conn(self, host: str, timeout: float):
        proxy = self._proxy_for(host)
        if proxy:
            conn = http.client.HTTPSConnection(
                proxy[0], proxy[1], timeout=timeout,
                context=ssl.create_default_context(),
            )
            # 隧道：让代理把后续字节转发到目标 host。必须在第一次 request 前调。
            conn.set_tunnel(host, 443)
        else:
            conn = http.client.HTTPSConnection(
                host, 443, timeout=timeout,
                context=ssl.create_default_context(),
            )
        return conn

    def acquire(self, host: str, timeout: float):
        with self._lock:
            bucket = self._idle.get(host) or []
            while bucket:
                conn = bucket.pop()
                # sock 为 None 表示对端已关（或从未连上），直接用会抛
                if getattr(conn, "sock", None) is not None:
                    conn.timeout = timeout
                    if conn.sock is not None:
                        conn.sock.settimeout(timeout)
                    return conn
                self._close_quietly(conn)
        return self._new_conn(host, timeout)

    def release(self, host: str, conn) -> None:
        with self._lock:
            bucket = self._idle.setdefault(host, [])
            if len(bucket) < _POOL_MAX_IDLE:
                bucket.append(conn)
                return
        self._close_quietly(conn)

    def discard(self, conn) -> None:
        self._close_quietly(conn)

    @staticmethod
    def _close_quietly(conn) -> None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - 关连接失败不影响任何事
            pass

    def close_all(self) -> None:
        with self._lock:
            buckets = list(self._idle.values())
            self._idle.clear()
        for bucket in buckets:
            for conn in bucket:
                self._close_quietly(conn)


_POOL = _HttpPool()

# 进程退出时归还所有空闲连接。不注册也不会崩（OS 会回收），但：
#   1. GUI 同一进程内会连续导出多次，空闲连接攒在池子里；不显式关掉，
#      用户的「导出完成」与端口释放之间没有确定的先后。
#   2. `close_all()` 本来就写好了，没人调用等于死代码——这种「写了但没接上」
#      的清理逻辑最容易被误当成已生效。
# 放在 `_POOL` 定义之后：注册时函数已存在，且 `atexit` 是「注册即持有引用」，
# 不依赖模块后续是否还被 import。
atexit.register(_POOL.close_all)


def _pooled_fetch(req, timeout: float):
    """走连接池的一次请求；异常语义与 `urllib.request.urlopen` 保持一致。

    **为什么只给 `api.github.com` 用**：`http.client` **不会跟随重定向**。
    实测 `https://github.com/{owner}/{repo}/raw/...` 返回 302 + 空 body，
    而 `urlopen` 会自动跟到 `raw.githubusercontent.com` 拿到 6034 字节真内容。
    图片下载走的正是这类会 302 的地址（user-attachments / github.com 直链），
    进池就等于静默拿到空文件。API 端点不重定向，所以只给它开池。

    **必须手工构造 `HTTPError`**：连接池路径拿不到 urllib 的异常包装。漏了这一步
    `except urllib.error.HTTPError` 那条分支永远不触发——限流等待、401/403/404 的
    提示全部失效，**而且不会有任何报错**，属于静默回归。
    """
    parsed = urllib.parse.urlparse(req.full_url)
    host = (parsed.hostname or "").lower()
    # path 必须带上 query，否则分页参数全丢（`?per_page=100&page=2` 会变成 `/pulls`）
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    method = (req.get_method() or "GET").upper()
    body = req.data
    headers = dict(req.header_items())

    conn = _POOL.acquire(host, timeout)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
    except (http.client.RemoteDisconnected, http.client.BadStatusLine,
            http.client.CannotSendRequest, http.client.NotConnected) as e:
        # 复用到了一条对端已关的连接。丢掉它、新建一条、重试一次。
        # **只重试一次**：再失败就是真故障，交给上层重试循环（它有退避与计数）。
        #
        # ⚠ 这里刻意**不**捕获宽泛的 `ConnectionError` / `OSError`：它们是
        # 「网络真的断了」而不是「这条连接恰好过期」，拿它们触发重连会掩盖真故障、
        # 让一次断网变成两次超时。只接「连接状态异常」这几个精确类型。
        _POOL.discard(conn)
        conn = _POOL._new_conn(host, timeout)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
        except BaseException:
            # 新建的连接也失败：这是真故障（网络断了 / 代理挂了），
            # 不在这里继续重试，交给上层 http_get 的重试循环（它有退避与计数）。
            _POOL.discard(conn)
            raise
    except BaseException:
        # 非白名单异常（`ssl.SSLError` / `OSError` / `TimeoutError` / 任何运行时错误）：
        # 连接状态未知，**必须 discard 再上抛**。以前这里没有兜底，异常从 try 里
        # 直接冒出去，`conn` 既不归还也不关闭 —— 长时间导出（几千个请求）会耗尽
        # 本地端口，表现为「跑到一半所有请求都失败」。
        #
        # 与上面「读正文失败」分支同口径；`_close_quietly` 吞异常，所以对已经
        # discard 过的旧 `conn` 再 discard 一次是幂等的（`_new_conn` 抛错时就会走到）。
        _POOL.discard(conn)
        raise

    try:
        payload = resp.read()
        resp_headers = dict(resp.getheaders())
        status = resp.status
    except BaseException:
        # 读正文失败（IncompleteRead 等）：连接状态未知，不能归还
        _POOL.discard(conn)
        raise

    # 3xx 必须当错误抛，不能当内容返回——池只用于不重定向的 host，
    # 真收到 3xx 说明前提被打破了，要让它响亮地失败而不是静默拿空 body。
    if status >= 400 or status in (301, 302, 303, 307, 308):
        _POOL.discard(conn)   # 错误响应的连接状态不可靠，别复用
        # 用 dict 而不是 resp.headers：`_header_get` 认 dict，大小写无关的处理
        # 已在它内部做掉。urlopen 抛的 HTTPError 带的是 HTTPMessage，两者都能被
        # `_header_get` 读，行为一致。
        #
        # fp 必须传**已读出的正文**（包成 BytesIO）：上层 `http_get` 的错误分支
        # 会调 `e.read()` 取 detail 拼进报错文案。传 None 会让 `e.read()` 抛
        # AttributeError，把「403 限流」变成「AttributeError: 'NoneType'」。
        raise urllib.error.HTTPError(
            req.full_url, status, f"HTTP {status}", resp_headers, io.BytesIO(payload))

    _POOL.release(host, conn)
    return payload, resp_headers



# --- 响应压缩 ---
# GitHub 的 REST / GraphQL 响应支持 gzip。官方文档从未写明这一点（只有响应头里的
# `Vary: Accept-Encoding` 间接佐证），但实测有效：同一个 commit 列表端点从 432.7 KB
# 降到 82.6 KB（5.2x），`git/trees?recursive=1` 从 17.2 MB 降到 3.08 MB（5.6x），
# 后者耗时 4.41s → 0.61s。
#
# ⚠ 图片下载**不加**这个头（见 `_fetch_image_once`）：它按 `Content-Length` 判断是否
# 超过 max_bytes，而压缩后的 Content-Length 与解压后字节数不是一回事，加了会让
# 「2MB 上限」的语义错乱。

def _header_get(headers, name: str) -> str:
    """大小写无关地取一个响应头。

    `_fetch_once` 返回的是 `dict(resp.headers)`，键名的大小写由**服务端**决定
    （GitHub 发的是 `Content-Encoding`，但代理或中间设备可能改写）。按精确名取
    会在遇到 `content-encoding` 时静默漏解压 → `json.loads` 炸成乱码。
    """
    if not headers:
        return ""
    want = name.lower()
    for k, v in headers.items():
        if str(k).lower() == want:
            return str(v or "")
    return ""


def _rate_limit_wait(headers) -> float | None:
    """按 GitHub 官方三段式算该等多久；不该等则返回 None。

    官方原文（docs.github.com → rate-limits-for-the-rest-api）的处理顺序：

      1. 有 `Retry-After` → 按它等。**secondary rate limit 常见，且常常只给这个**
      2. 否则 `X-RateLimit-Remaining == 0` → 按 `X-RateLimit-Reset` 等（primary limit）
      3. 两者都没有 → 等 ≥60s

    **历史 bug（本函数就是修它的）**：旧实现只认第 2 条。于是「只带 Retry-After
    的 403」走不到任何等待分支，直接抛 RuntimeError 打死整轮导出——现场表现是
    「网络一抖导出就失败」，用户重跑一次又好了，查不出原因。

    返回 None 表示「不是限流等待场景」，调用方应回落到第 3 条（等 60s）。
    """
    ra = _header_get(headers, "Retry-After")
    if ra:
        try:
            return max(1.0, float(ra))
        except (TypeError, ValueError):
            # 有头但值看不懂（HTTP-date 形式等）→ 保守等一分钟
            return 60.0

    remaining = _header_get(headers, "X-RateLimit-Remaining")
    if remaining.strip() == "0":
        reset = _header_get(headers, "X-RateLimit-Reset").strip()
        # Reset 缺失 / 为空时不能算 `int(0) - now + 1`：那是个很大的负数，
        # 下面的 `wait > 0` 直接跳过、返回 1.0，等于「配额已用尽却只等 1 秒
        # 就继续硬打」，下一次请求必然又是 403，把重试次数白白耗光。
        # 与 http_get 成功路径同口径：没给时间就按官方第三段等 60s。
        if not reset:
            return 60.0
        try:
            wait = int(reset) - int(time.time()) + 1
        except (TypeError, ValueError):
            return 60.0
        return max(1.0, float(wait)) if wait > 0 else 1.0

    return None


def _looks_like_rate_limit(detail: str) -> bool:
    """错误正文是不是在说「被限流」。

    为什么需要它：**权限不足的 403 与限流的 403 长得一样**（都是 403、都没有
    `Retry-After`、`X-RateLimit-Remaining` 也都还是正常值）。如果不区分，一次
    「Token 没勾 repo 权限」会先白等 60s 再重试 3 次 = 180 秒，然后才报错，
    用户会以为程序卡死。

    GitHub 的两种限流文案（实测）：
      - primary:   "API rate limit exceeded for user ID xxx."
      - secondary: "You have exceeded a secondary rate limit."
    两者都含 "rate limit"，所以一个子串判断就够。
    """
    low = (detail or "").lower()
    return "rate limit" in low


class GzipDecodeError(RuntimeError):
    """响应声明了 gzip，但正文解不开。

    为什么要一个专门的异常，而不是继续「失败就按明文返回」：回退成**仍是 gzip
    的字节**只是把崩溃点往后推——`json.loads` / `body.decode("utf-8")` 会抛
    `UnicodeDecodeError`，而那是**没有**被 `http_get` / `graphql_post` 的
    except 覆盖的类型，串行调用点会直接「导出失败」退出、并发段静默缺数据。
    抛一个自己人认识的异常，才能落在「重试 → 耗尽后给可读提示」这条正路上。
    """


def _gzip_decode(body: bytes, headers: dict, strict: bool = True) -> bytes:
    """按 `Content-Encoding` 解压响应正文；非 gzip 时原样返回。

    失败形态有三类，**必须全部接住**：

    - `gzip.BadGzipFile`：代理声明 gzip 却发明文（`OSError` 子类）；
    - `EOFError`：合法 gzip 流被截断；
    - `zlib.error`：deflate 结构损坏（CRC / 长度字段非法等）。**它不是
      `OSError` 子类**，漏掉会让异常穿过 `http_get` / `graphql_post` 的三层
      except：串行调用点直接「导出失败」退出，并发段只留一行 `[warn]` 并
      静默丢数据。

    `strict` 决定失败后的动作，两种都要：

    - `True`（默认，**成功路径用**）：抛 `GzipDecodeError`，交给重试循环；
    - `False`（**只给拼错误详情的路径用**）：按明文返回。那几处只取 `[:300]`
      拼提示，正文本来就是 best-effort，不该因为一个坏流把「403 权限不足」
      变成另一个异常、把真正的失败原因盖掉。

    **多值头**：`Content-Encoding` 允许逗号列表（代理常加 `, identity`）。旧实现
    用 `enc != "gzip"` 精确匹配，遇到 `gzip, br` 会**静默不解压**，把 gzip 字节
    当明文交给 `json.loads`。

    三个接入点缺一不可：`http_get` 成功路径、`http_get` 错误路径（`HTTPError`
    的 body 同样可能是 gzip 的，漏了会让错误提示变乱码）、`graphql_post`。
    """
    enc = _header_get(headers, "Content-Encoding").lower()
    codings = [c.strip() for c in enc.split(",") if c.strip()]
    if "gzip" not in codings or not body:
        return body
    try:
        return gzip.decompress(body)
    except (OSError, EOFError, zlib.error) as e:
        if not strict:
            return body
        raise GzipDecodeError(f"响应解压失败: {type(e).__name__}: {e}") from e


# --- 阶段表：顺序即执行顺序，权重只影响进度条平滑度，不影响导出行为 ---
# 新增阶段时必须在此登记，否则进度条会缺失该段（见 AGENTS.md）。
#
# **两张表，别追加**：导出与全量检查是两条独立的流水线，各有自己的阶段。
# 曾经想「把检查阶段 append 进 STAGES」，实测会让导出最后一帧的 overall 从 100
# 掉到 98——新阶段从未上报，却已经进了 live_weight 的分母（静默回归，日志正常）。
# 所以这里用 set_stage_table(kind) 整表切换，而不是往同一张表里加。
STAGES = [
    ("仓库信息", 1),
    ("Tags/Releases", 2),
    ("Release 对比", 3),
    ("Commits", 4),
    ("Commit diff", 12),
    ("Pull Requests", 10),
    ("PR 详情", 18),
    ("Issues", 6),
    ("Issue 关联", 2),
    ("文件树", 3),
    ("文件内容", 20),
    ("仓库图片", 12),
    ("正文图片", 5),
    ("Branches", 1),
    ("分支对比", 3),
    ("分支 diff", 3),
    ("写出数据", 1),
]

# 全量检查（`fullcheck.run()`）自己的阶段表。与 STAGES 是**两张独立的表**，
# 由 set_stage_table() 整表切换，绝不混在一张表里（理由见上面的注释）。
# 检查不做网络重活：读包与离线判定占大头，联网只占最后两项。
CHECK_STAGES = [
    ("读取本地包", 3),
    ("离线判定", 8),
    ("远端总数", 4),
    ("提交缺口", 4),
    ("文件与图片", 4),
    ("写出报告", 1),
]

STAGE_TABLES = {"export": STAGES, "check": CHECK_STAGES}

_STAGE_ORDER = [name for name, _ in STAGES]
_STAGE_WEIGHT = dict(STAGES)
_STAGE_INDEX = {name: i for i, name in enumerate(_STAGE_ORDER, 1)}
# 当前生效的是哪张表（"export" / "check"），仅用于诊断与单测
_CURRENT_TABLE = {"kind": "export"}


def set_stage_table(kind: str) -> None:
    """把进度统计切到指定的阶段表，并重置本轮的进度状态。

    **必须在任何 progress() 调用之前调用**：export() 与 fullcheck.run() 各自在入口
    切一次。两张表的阶段名互不重叠，切错表会让 progress() 找不到阶段（idx=0、
    stage_w=0），表现为进度条不动——所以入口处只认 STAGE_TABLES 里的 key，未知值
    直接抛错，避免拼写错误被静默吞掉。

    这里用**原地改写**而不是重新绑定：`_STAGE_ORDER` 等是模块级全局，progress()
    每次按名字读取，重新绑定也能工作；但原地改能让任何持有引用的调用方（含测试）
    看到同一份数据，省掉一类「改了这个忘了那个」的麻烦。
    """
    table = STAGE_TABLES.get(kind)
    if table is None:
        raise ValueError(f"未知的阶段表: {kind!r}（可选 {sorted(STAGE_TABLES)}）")
    _STAGE_ORDER[:] = [name for name, _ in table]
    _STAGE_WEIGHT.clear()
    _STAGE_WEIGHT.update(table)
    _STAGE_INDEX.clear()
    _STAGE_INDEX.update({name: i for i, name in enumerate(_STAGE_ORDER, 1)})
    _CURRENT_TABLE["kind"] = kind
    reset_progress()
# 全局进度按「本轮实际会执行的阶段」折算：跳过某阶段（--no-assets / --skip-details）时，
# 其权重在分子与分母中一并剔除，保证最终仍能到 100%，且不会因分母变动而忽高忽低。
_STAGE_DECLARED = {"max_idx": 0}
# 本轮实际出现过的阶段名，用于判断哪些阶段被跳过
_SEEN_STAGES: set = set()
# 单调保护：全局百分比只增不减，阶段切换时不会倒退
_LAST_OVERALL = {"value": 0}
# 本轮资产索引写盘失败次数。`save_asset_index()` 内部已经打过 [warn]，
# 但那条日志滚过去就没了；调用点（两个 finally）拿不到 meta，所以在模块级
# 计数，由 export() 收尾时写进 file_stats。索引写不进去意味着下一轮要重下
# 全部图片（几百次请求），这个代价必须能在报告里查到，而不是只留在日志里。
_INDEX_SAVE_FAILED = {"n": 0}


def _mark_stage(stage: str) -> None:
    """记录阶段已执行：用于判断跳过项，并维护实际执行到的最大下标。"""
    if stage in _STAGE_WEIGHT:
        _SEEN_STAGES.add(stage)
    idx = _STAGE_INDEX.get(stage, 0)
    if idx > _STAGE_DECLARED["max_idx"]:
        _STAGE_DECLARED["max_idx"] = idx


def reset_progress() -> None:
    """重置本轮的进度状态，必须在每轮 export() 开头调用一次。

    这三个状态是模块级全局，只在进程启动时初始化一次。GUI 里切换组合后再点导出，
    是在**同一个进程**内第二次调用 export()，若不清零：
    - `_LAST_OVERALL` 仍是上一轮的 100，单调保护 max() 会把新一轮首帧直接顶到 100%，
      表现为「进度条从 0 一下冲到 100，导出其实在正常跑」；
    - `_SEEN_STAGES` / `_STAGE_DECLARED` 仍是上一轮的值，跳过阶段（--no-assets /
      --skip-details）的折算失效，`stage_n` 与实际执行阶段数对不上。
    """
    _SEEN_STAGES.clear()
    _STAGE_DECLARED["max_idx"] = 0
    _LAST_OVERALL["value"] = 0
    _INDEX_SAVE_FAILED["n"] = 0


def progress(stage: str, done: int, total: int, note: str = "") -> None:
    """人类可读进度 + 供 GUI 解析的机器行。

    ``overall`` 为全局加权百分比（0-100），由本函数统一算好，GUI 直接使用，
    保证整个导出过程单调递增、阶段切换不倒退。
    """
    _mark_stage(stage)
    total = max(0, int(total or 0))
    done = max(0, int(done or 0))
    done = min(done, total) if total else done
    pct = int(done * 100 / total) if total else 0

    # 全局进度：把「实际会执行的阶段」重新编号，权重按比例缩放后再累加。
    # 关键点：分子与分母必须用同一套权重口径 —— 跳过阶段的权重既要从分母扣除，
    # 也不能再出现在 before 里，否则后面阶段的百分比会被挤到 100% 附近。
    max_idx = _STAGE_DECLARED["max_idx"]
    idx = _STAGE_INDEX.get(stage, 0)
    # 视为跳过的阶段：出现在当前阶段之前、但本轮从未出现过的阶段
    skipped_names = {
        n for i, n in enumerate(_STAGE_ORDER, 1)
        if i < max_idx and n not in _SEEN_STAGES
    }
    live_weight = {n: w for n, w in _STAGE_WEIGHT.items() if n not in skipped_names}
    denom = max(1, sum(live_weight.values()))
    before = sum(live_weight[n] for n in _STAGE_ORDER[: idx - 1] if n in live_weight) if idx else 0
    stage_w = live_weight.get(stage, 0)
    raw = int((before + stage_w * (done / total if total else 0)) * 100 / denom)
    # 单调保护：分母变化或阶段切换都可能让 raw 回落，这里取历史最大值
    overall = max(_LAST_OVERALL["value"], max(0, min(100, raw)))
    _LAST_OVERALL["value"] = overall

    bar = f"[{done}/{total} {pct:3d}%]"
    suffix = f" · {note}" if note else ""
    log(f"  {stage} {bar}{suffix}")
    # 显示用序号：跳过阶段不占编号，避免出现 [7/15] 却只有 14 个阶段在跑
    live_order = [n for n in _STAGE_ORDER if n in live_weight]
    shown_idx = (live_order.index(stage) + 1) if stage in live_weight else idx
    payload = {
        "stage": stage,
        "done": done,
        "total": total,
        "note": note,
        "stage_idx": shown_idx,
        "stage_n": len(live_weight),
        "overall": overall,
    }
    # 必须与 log() 共用同一个出口：机器行里同样带上游可控文本（note 就是
    # commit 首行 / PR 标题），GBK 控制台下同样会抛 UnicodeEncodeError；
    # 而这一行的崩溃点在进度上报里，会把整轮导出打死在一个「只是显示」的地方。
    _safe_print("__PROGRESS__" + json.dumps(payload, ensure_ascii=False))


def stage_begin(stage: str, total: int = 0) -> None:
    """标记阶段开始（total=0 表示总数暂未知），让进度条至少显示当前阶段名。"""
    progress(stage, 0, total)


def make_throttle(step_pct: int = 1):
    """返回「每跨过 step_pct% 才发一次」的节流判定函数，用于高频循环。

    节流状态放在闭包里，progress() 保持无状态，便于测试。
    ``step_pct`` 必须真正生效：按「跨过的档位」判定（档位 = pct // step_pct），
    否则传 5 / 50 会静默退化为 1% 刷屏。阶段首尾（done<=0 / done>=total）始终放行。
    """
    step = max(1, int(step_pct or 1))

    def should(stage: str, done: int, total: int) -> bool:
        if done <= 0 or done >= total:
            return True
        pct = int(done * 100 / total) if total else 0
        slot = pct // step            # 跨过的 step 档位号（step=1 时等价于 pct）
        if slot != should.last_slot:
            should.last_slot = slot
            return True
        return False

    should.last_slot = -1
    return should


def short_sha(sha: str | None) -> str:
    return (sha or "")[:7]


def _http_error_hint(code) -> str:
    """把常见 HTTP 错误码翻译成可操作提示（供 http_get 的两条出口共用）。"""
    if code == 401:
        return "（Token 无效或已过期，请检查 Token）"
    if code == 403:
        return "（Token 权限不足或触发限流，请检查 Token 权限 / 稍后重试）"
    if code == 404:
        return "（资源不存在，或无权限访问该私有仓库）"
    if code == 429:
        return "（请求过于频繁被限流，请稍后重试）"
    if isinstance(code, int) and code >= 500:
        return "（GitHub 服务端错误，可稍后重试）"
    return ""


def _transport_hint(err) -> str:
    """把「传输层中断」翻译成可操作提示（补在错误信息前面）。

    与 `_http_error_hint` 分开：那个按 HTTP 状态码翻译，这个按异常类型。
    两者都会出现在最终错误里，`http_get` 的兜底路径把两个拼在一起。
    """
    if isinstance(err, http.client.IncompleteRead):
        return "（响应正文没读完，连接中途被断开；属临时网络故障，可重试）"
    if isinstance(err, http.client.RemoteDisconnected):
        return "（服务端提前断开连接且未返回响应；可重试）"
    if isinstance(err, (http.client.BadStatusLine, http.client.LineTooLong)):
        return "（响应格式异常，通常是连接被中间设备截断；可重试）"
    if isinstance(err, http.client.NotConnected):
        return "（连接未建立；检查代理 / 防火墙设置）"
    if isinstance(err, TimeoutError):
        return "（读取超时；网络较慢或响应过大，可重试）"
    if isinstance(err, GzipDecodeError):
        # 常见成因：中间代理改写了 Content-Encoding，或响应流在中途被截断。
        return "（响应正文解压失败，通常是代理改写了 Content-Encoding 或流被截断；可重试）"
    return "（连接异常，可重试）"


def _read_error_body(err, what: str = "") -> bytes:
    """读 `HTTPError` 的正文；读失败**不许**逃逸成 `IncompleteRead`。

    为什么需要这一层：`err.read()` 走的是同一条可放弃通道，但它抛出的
    `http.client.IncompleteRead` 是 `HTTPException` 子类，**既不是 `HTTPError`
    也不是 `URLError` / `OSError`**——而我们调用它的位置**就在** `except
    HTTPError` 块内部。异常从自己的 except 块里冒出去，没有任何外层分支接得住，
    会直接打死整轮导出。

    读不到正文并不影响判定：状态码已经拿到了，提示可以降级成「HTTP 403 for
    <url>」。所以这里吞掉并返回空字节，只留一行 `[warn]` 说明正文没读到。
    """
    try:
        return _io_call(lambda: err.read(), what)
    except (http.client.HTTPException, OSError) as e:
        log(f"  [warn] 读取错误正文失败（{type(e).__name__}），按无正文处理: {e}")
        return b""


def http_get(url: str, token: str | None, accept: str = "application/vnd.github+json"):
    headers = {
        "Accept": accept,
        "User-Agent": f"Mirror_export/{VERSION}",
        "X-GitHub-Api-Version": "2022-11-28",
        # 请求 gzip：实测带宽降到 1/4~1/6（见 _gzip_decode 的注释）。
        # 解压统一在 _gzip_decode 里做，三个接入点缺一不可。
        "Accept-Encoding": "gzip",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    last_err = None
    for attempt in range(MAX_RETRIES):
        # 检查点放在重试循环最开头：每次尝试前都能退出，且不依赖任何分支
        check_cancel()
        req = urllib.request.Request(url, headers=headers)
        try:
            # 整次「连接 + 读完正文」作为一次可放弃 IO：中断时立刻返回，不等 timeout
            body, resp_headers = _io_call(lambda r=req: _fetch_once(r, 60), url)
            body = _gzip_decode(body, resp_headers)
            remaining = _header_get(resp_headers, "X-RateLimit-Remaining")
            # 只在**确实为 0**时主动等待。旧实现写 `int(remaining) < 5`，但官方
            # 明确说这个值因多区域处理会忽高忽低、不可当精确值用（"avoid logic
            # that depends on an exact remaining count"），于是「剩 4 次」就停下来
            # 干等一小时的情况完全没必要——真用完会在下一次请求拿 403。
            if remaining.strip() == "0":
                reset = _header_get(resp_headers, "X-RateLimit-Reset").strip()
                # Reset 缺失时不能算 `int(0) - now + 1`：那是个很大的负数，
                # 下面的 `if wait > 0` 直接跳过等待，等于「配额已用尽却继续硬打」。
                # 与 _rate_limit_wait 同口径：没给时间就按官方第三段等 60s。
                wait = 60
                if reset:
                    try:
                        wait = int(reset) - int(time.time()) + 1
                    except (TypeError, ValueError):
                        wait = 60
                if wait > 0:
                    # 日志要说**实际**睡多久：单次等待被截到 RATE_LIMIT_NAP_MAX，
                    # 而 reset 可能在一小时后。写成「等待 1092s」会让人以为
                    # 程序要睡满 18 分钟，实际只睡 90s 就继续下一轮。
                    log(f"  [rate-limit] 剩余 0（配额将在 {wait}s 后重置），"
                        f"本轮先等 {min(wait, RATE_LIMIT_NAP_MAX):.0f}s ...")
                    _rate_limit_backoff(wait)
            ctype = _header_get(resp_headers, "Content-Type")
            if "application/json" in ctype:
                return json.loads(body.decode("utf-8")), resp_headers
            return body, resp_headers
        except urllib.error.HTTPError as e:
            # 先记录：任何会 continue 重试的分支都必须更新 last_err，
            # 否则重试耗尽后报错文案里是 None，无法判断是限流/权限/网络。
            last_err = e
            if e.code in (403, 429):
                wait = _rate_limit_wait(e.headers)
                if wait is None:
                    # 没有 Retry-After、也没有 Reset 头时不能无脑等 60s：
                    # 权限不足的 403 长得一模一样，白等 3×60s 才报错会让人以为卡死。
                    # 先读一下错误正文，确认是不是限流文案。
                    raw_probe = _read_error_body(e, url)
                    detail = _gzip_decode(raw_probe, dict(e.headers or {}), strict=False).decode(
                        "utf-8", errors="replace")[:300]
                    if not _looks_like_rate_limit(detail):
                        raise RuntimeError(
                            f"HTTP {e.code} for {url}{_http_error_hint(e.code)}: {detail}"
                        ) from e
                    # 官方三段式的第三段：确认是限流但没给任何时间头 → 等 60s
                    wait = 60.0
                    log(f"  [rate-limit] HTTP {e.code}（无 Retry-After / Reset），"
                        f"按 {wait:.0f}s 退避 ...")
                else:
                    # 日志要说**实际**睡多久：单次等待上限 RATE_LIMIT_NAP_MAX，
                    # 而 reset 可能在一小时后。写「等待 1092s」会让人以为
                    # 要睡满 18 分钟。
                    log(f"  [rate-limit] HTTP {e.code}（{wait:.0f}s 后恢复），"
                        f"本轮先等 {min(wait, RATE_LIMIT_NAP_MAX):.0f}s ...")
                _rate_limit_backoff(wait)
                continue
            if e.code >= 500:
                _sleep(BACKOFF ** attempt)
                continue
            # 错误正文同样可能卡在网络上（服务端先发头再慢吞吞吐 body），走同一条可放弃通道；
            # 且它同样可能是 gzip 的——不解压会让 detail 变成一片乱码。
            raw_detail = _read_error_body(e, url)
            detail = _gzip_decode(raw_detail, dict(e.headers or {}), strict=False).decode(
                "utf-8", errors="replace")[:300]
            raise RuntimeError(
                f"HTTP {e.code} for {url}{_http_error_hint(e.code)}: {detail}"
            ) from e
        except urllib.error.URLError as e:
            # 与传输层中断同口径：可继续的降级也要留一行痕迹，否则用户只看到
            # 「重试耗尽」的最终报错，不知道中间到底发生了什么。
            last_err = e
            log(f"  [warn] 连接失败（第 {attempt + 1}/{MAX_RETRIES} 次），重试: "
                f"{type(e).__name__}: {e}")
            _sleep(BACKOFF ** attempt)
        except GzipDecodeError as e:
            # 成功路径解压失败：可重试（多半是代理 / 中间设备偶发改写或截断）。
            last_err = e
            log(f"  [warn] 响应解压失败（第 {attempt + 1}/{MAX_RETRIES} 次），重试: {e}")
            _sleep(BACKOFF ** attempt)
        except (http.client.HTTPException, OSError) as e:
            # 传输层中断：连接被对端断开、正文没读完、状态行残缺、超时。
            #
            # **这一条必须排在 HTTPError / URLError 之后**：HTTPError 是 URLError
            # 子类、URLError 是 OSError 子类，顺序反过来就永远走不到上面两条分支，
            # 限流等待与 401/403/404 的提示全废。
            #
            # 为什么不接住就会打死整轮导出（实测）：http.client.IncompleteRead 的
            # 继承链是 IncompleteRead → HTTPException → Exception，**既不是
            # HTTPError 也不是 URLError，更不是 OSError**。以前它直接冒泡：
            # 一次中途断流就让导出停在「拉取 pull requests ...」，一次重试都没有。
            # 同类还有 RemoteDisconnected / BadStatusLine / LineTooLong /
            # NotConnected —— 都属于「重试一下很可能就好」的临时故障。
            last_err = e
            log(f"  [warn] 连接中断（第 {attempt + 1}/{MAX_RETRIES} 次），重试: "
                f"{type(e).__name__}: {e}")
            _sleep(BACKOFF ** attempt)
    if last_err is None:
        raise RuntimeError(f"请求失败 {url}: 重试 {MAX_RETRIES} 次仍未成功（未捕获到具体异常）")
    # 兜底路径同样附可操作提示：403/429/5xx 走重试耗尽时，光有
    # "HTTP Error 403: HTTP 403" 用户仍不知道是限流还是权限问题。
    code = getattr(last_err, "code", None)
    raise RuntimeError(
        f"请求失败 {url}{_http_error_hint(code)}: "
        f"{_transport_hint(last_err)}{last_err}"
    )


class Paginated(list):
    """``paginate`` / ``paginate_skipping`` 的返回容器：仍是 list，额外带截断元信息。

    为什么是 list 子类而不是 (items, meta) 二元组或 dict：
    10 处调用点全都按 list 用（切片、``len()``、``for``、直接赋给字段），
    改返回类型会大面积污染调用方与测试；子类让这些用法零改动。

    **切片会退化成普通 list**（``list.__getitem__`` 返回 list），所以任何
    需要保留标记的地方都必须显式构造 Paginated，不能先切再返回。

    · ``truncated``：撞上了 ``max_items`` 上限，上游**可能**还有更多；
    · ``capped``：撞上了 10000 条防御上限（比 truncated 更严重，说明分页失控）。
    """

    def __init__(self, items=(), truncated: bool = False, capped: bool = False):
        super().__init__(items)
        self.truncated = truncated
        self.capped = capped


def rewrap_paginated(items, source) -> "Paginated":
    """用新的条目序列重建 ``Paginated``，并**原样搬运** ``source`` 的截断标记。

    用途：调用方需要对 paginate 的结果再过滤/裁剪一次（例如 issues 防御性剔除
    PR）。``list`` 的切片与列表推导都会退化成普通 list、把标记丢掉，而
    ``meta["paginate_truncated"]`` 靠 ``getattr(..., "truncated")`` 取值——
    丢标记就等于「撞上上限」这件事永远报不出来。

    标记只从 ``source`` 抄，不在过滤结果上重算：过滤不会改变「上游是否还有更多」。
    """
    return Paginated(
        items,
        truncated=bool(getattr(source, "truncated", False)),
        capped=bool(getattr(source, "capped", False)),
    )


def paginate(url: str, token: str | None, max_items: int, label: str):
    """max_items<=0 或 None → 一直翻页直到没有数据。

    截断标记按**事实**判定，不按 ``len(items) >= max_items`` 猜：上游条目数正好
    等于上限、且循环因「本页不满 100 条」正常退出时，其实是已经到底了，
    长度比较会假阳性（把「知道」说成「不知道」）。因此用 ``ended_naturally``
    记录「循环是因为没有更多数据才退出的」，只有「撞上 max_items 被迫停下」
    才算截断。
    """
    unlimited = max_items is None or int(max_items) <= 0
    items = []
    page = 1
    capped = False
    ended_naturally = False
    sep = "&" if "?" in url else "?"
    while unlimited or len(items) < max_items:
        check_cancel()   # 每翻一页检查一次（http_get 内也有，这里是翻页粒度的显式契约）
        u = f"{url}{sep}per_page=100&page={page}"
        batch, _ = http_get(u, token)
        if not batch:
            ended_naturally = True
            break
        if not isinstance(batch, list):
            items.append(batch)
            ended_naturally = True
            break
        items.extend(batch)
        log(f"  {label}: 已获取 {len(items)}")
        if len(batch) < 100:
            ended_naturally = True
            break
        page += 1
        # 防御：单次最多 10000 条，避免异常翻页
        if page > 100:
            log(f"  [warn] {label}: 已达 10000 条保护上限，停止翻页")
            capped = True
            ended_naturally = True   # 是「翻不动了」，不是「撞上 --max-* 上限」
            break
    if unlimited:
        return Paginated(items, capped=capped)
    # 每页进 100 条，items 会越过 max_items（max_items=80 时实际是 100）。
    # 只有「因为凑够条数才退出」才算截断；capped 那支已经标记过 ended_naturally。
    return Paginated(items[:max_items],
                     truncated=not ended_naturally,
                     capped=capped)


def paginate_skipping(url: str, token: str | None, max_items: int, label: str, skip=None):
    """按页拉取，**只统计被保留的条目**，凑满 max_items 即停。

    与 ``paginate`` 的区别：``paginate`` 的 ``max_items`` 统计的是原始条目数；
    这里 ``skip(item)`` 为真的条目会被丢弃且不计数。

    GitHub 的 ``/issues`` 接口会把 PR 也混在列表里，调用方需要按「真正的 issue 数」
    控制上限。旧实现用 ``max_issues * 2`` 这种倍数启发式，一旦 PR 占比超过一半就会
    取不够数；这里改为边翻页边过滤，凑满即停（``max_items<=0`` 表示翻到没有为止）。
    """
    unlimited = max_items is None or int(max_items) <= 0
    items = []
    page = 1
    capped = False
    ended_naturally = False
    sep = "&" if "?" in url else "?"
    while True:
        check_cancel()   # 同上：翻页粒度
        u = f"{url}{sep}per_page=100&page={page}"
        batch, _ = http_get(u, token)
        if not batch:
            ended_naturally = True
            break
        if not isinstance(batch, list):
            # 与 `paginate` 对齐：非 list 响应（单对象）也要收下再停。
            # 旧实现直接 break，那条数据被静默丢弃——调用方拿到的是「翻页
            # 正常结束」，完全看不出少了一条。
            items.append(batch)
            ended_naturally = True
            break
        last_page = len(batch) < 100
        skipped_here = 0
        for idx, it in enumerate(batch):
            if skip is not None and skip(it):
                skipped_here += 1
                continue
            items.append(it)
            if not unlimited and len(items) >= max_items:
                # 撞上上限 → 真截断。但若恰好凑满在本页最后一条、且本页不满
                # 100 条、且本页没有被 skip 的条目（已经是最后一页），那才是
                # 「正好到底」，不算截断。只要本页有被 skip 的 PR，就不能由
                # 「本页不满 100」推出「后面没有更多 issue」——过滤会吃掉页内
                # 名额，只剩一半 issue 的满页之后仍可能有下一页。
                if last_page and idx == len(batch) - 1 and skipped_here == 0:
                    ended_naturally = True
                    break
                # 提前返回只可能是撞上了上限（unlimited 时不会进这个分支）
                return Paginated(items, truncated=True)
        log(f"  {label}: 已获取 {len(items)}（原始 {page} 页）")
        if ended_naturally or (last_page and skipped_here == 0):
            ended_naturally = True
            break
        page += 1
        # 防御：单次最多 10000 条，避免异常翻页
        if page > 100:
            log(f"  [warn] {label}: 已达 10000 条保护上限，停止翻页")
            capped = True
            ended_naturally = True   # 是「翻不动了」，不是「撞上 --max-* 上限」
            break
    return Paginated(items,
                     truncated=(not unlimited and not ended_naturally),
                     capped=capped)


def slim_user(u: dict | None) -> dict:
    if not u:
        return {}
    return {
        "login": u.get("login"),
        "avatar_url": u.get("avatar_url"),
        "html_url": u.get("html_url"),
    }


def slim_label(l: dict) -> dict:
    return {"name": l.get("name"), "color": l.get("color") or "6e7681"}


def slim_milestone(m: dict | None):
    if not m:
        return None
    return {"title": m.get("title"), "state": m.get("state"), "due_on": m.get("due_on")}


def map_pr(item: dict, files: list | None = None, comments: list | None = None) -> dict:
    return {
        "number": item.get("number"),
        "title": item.get("title"),
        "state": item.get("state"),
        "draft": item.get("draft") or False,
        "merged_at": item.get("merged_at"),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "closed_at": item.get("closed_at"),
        "user": slim_user(item.get("user")),
        "assignees": [slim_user(a) for a in (item.get("assignees") or [])],
        "labels": [slim_label(l) for l in (item.get("labels") or [])],
        "milestone": slim_milestone(item.get("milestone")),
        # /pulls 列表项**没有** comments / review_comments 字段（实测字段表里
        # 只有 comments_url / review_comment_url）。这里写 0 属于「没问过就编数字」，
        # 与「失败 ≠ 空结果」同一条纪律冲突，故一律写 None 表示未知：
        #   · comments 由 PR 详情段抓到评论后回写真实条数；
        #   · review_comments（行级评审意见）不在本镜像范围内，永远 None。
        # 查看器用 `${pr.comments || 0}` 渲染，None 与 0 显示效果一致。
        "comments": item.get("comments"),
        "review_comments": item.get("review_comments"),
        # 这四个统计量在 /pulls 列表端点里同样缺席（实测字段表只有
        # additions/deletions 出现在 /pulls/{n} 单条详情里，列表项没有）。
        # 写 `or 0` 等于「没问过就编数字」，会把所有 PR 显示成 +0 -0 0 文件。
        # 一律写 None 表示未知，真实值由 backfill_pr_stats() 从已抓到的
        # files[] / commits_list 回填，零额外请求。
        "commits": item.get("commits"),
        "changed_files": item.get("changed_files"),
        "additions": item.get("additions"),
        "deletions": item.get("deletions"),
        "body": item.get("body") or "",
        "html_url": item.get("html_url"),
        "head": {
            "ref": (item.get("head") or {}).get("ref"),
            "sha": (item.get("head") or {}).get("sha"),
            "label": (item.get("head") or {}).get("label"),
        },
        "base": {
            "ref": (item.get("base") or {}).get("ref"),
            "sha": (item.get("base") or {}).get("sha"),
            "label": (item.get("base") or {}).get("label"),
        },
        # 只有 merged_at 非空才算已合并。closed PR 可能未合并（直接关闭）或被合并，
        # 不能用 state == "closed" 推断。
        "merged": bool(item.get("merged_at")),
        "files": files or [],
        "issue_comments": comments or [],
    }


def pr_truncation_flags(files_fetched: bool, raw_files, comments_fetched: bool,
                        raw_comments, raw_commits) -> dict:
    """由 ``paginate`` 的返回值推导 PR 详情的三个截断标记（唯一实现）。

    **判据只认 ``Paginated.truncated``，禁止用 ``len(x) >= 上限`` 重算**：
    上游条目数正好等于上限且没有下一页时，长度比较会假阳性——把「已经知道
    全了」说成「被截断了」，与本 PR 同一条纪律的反向违反。

    三个标记的含义都是「本地拿到的是下界」：
    · ``files_truncated``：撞 300 条上限，``changed_files`` / ``additions`` /
      ``deletions`` 由 ``backfill_pr_stats`` 求和，同样是下界；
    · ``commits_truncated``：撞 100 条上限，``commits`` 只是下界；
    · ``comments_truncated``：撞 200 条上限，查看器显示 ``200+``。

    没抓过（``*_fetched`` 为假）时一律 False：那时不是「截断」，是「未知」。
    """
    return {
        "files_truncated": bool(files_fetched and getattr(raw_files, "truncated", False)),
        "commits_truncated": bool(getattr(raw_commits, "truncated", False)),
        "comments_truncated": bool(comments_fetched and getattr(raw_comments, "truncated", False)),
    }


def issue_comments_truncated(comments_fetched, raw_comments,
                             upstream_total, local_count) -> bool:
    """Issue 评论是否被 200 条上限截断（纯函数，单测直接覆盖）。

    两手都看：分页标记（Paginated.truncated，撞 200 上限）+ 上游给的评论总数
    （总数 > 本地抓到的条数也是被截断）。PR 侧只看分页标记——
    /pulls/{n}/comments 的列表接口没有可靠的计数可比。
    没抓过（comments_fetched 为假）时一律 False：那时不是「截断」，是「未知」。
    """
    if not comments_fetched:
        return False
    return bool(getattr(raw_comments, "truncated", False)
                or (upstream_total or 0) > local_count)


def backfill_pr_stats(entry: dict) -> dict:
    """用已抓到的 files[] / commits_list 回填 PR 统计量（零额外请求）。

    /pulls 列表端点不返回 additions / deletions / changed_files / commits，
    map_pr 已把它们写成 None（未知）。但 PR 详情段本来就抓了 files[]（每个
    文件自带 additions / deletions）和 commits_list，真实值一直在手里，只是
    从来没写回去——查看器于是把所有 PR 显示成 +0 -0 0 文件。

    · files 确实在手里（``pr_files_done``）→ 三个文件统计量按 files[] 求和/计数
    · files 没抓到 → 保持 None（未知），不许写 0
    · commits 走 ``pr_commits_done``（与复用判据同一份实现）

    **判据必须与 ``pr_reuse_ok`` 完全一致**，不能这里看 ``files_fetched``、
    那里看 ``pr_files_done``：老包「files 非空但没有 files_fetched 标记」会被
    复用判据认成已抓（于是命中缓存、不再重抓），却被这里认成没抓（于是跳过
    回填）——统计量就永远补不上，而 PR.md 承诺的是「老包就地补齐即可」。

    **返回新 dict，不原地改传入对象**：复用路径传进来的 ``old`` 是
    ``prev_prs`` 里的缓存对象，原地写字段会污染读盘缓存对象（其它引用会看到
    被改过的值）；拷贝一份再补齐，调用方用返回值即可。

    ``changed_files`` 与求和同一口径（只计 dict 项）：上游若混进脏数据，
    计数与求和不能一个算一个不算。
    """
    out = dict(entry)
    files = out.get("files")
    if pr_files_done(out) and isinstance(files, list):
        valid = [f for f in files if isinstance(f, dict)]
        out["changed_files"] = len(valid)
        out["additions"] = sum(int(f.get("additions") or 0) for f in valid)
        out["deletions"] = sum(int(f.get("deletions") or 0) for f in valid)
    commits_list = out.get("commits_list")
    if pr_commits_done(out) and isinstance(commits_list, list):
        out["commits"] = len(commits_list)
    return out


def map_issue(item: dict, comments: list | None = None) -> dict:
    pr = item.get("pull_request") or {}
    return {
        "number": item.get("number"),
        "title": item.get("title"),
        "state": item.get("state"),
        "state_reason": item.get("state_reason"),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "closed_at": item.get("closed_at"),
        "user": slim_user(item.get("user")),
        "assignees": [slim_user(a) for a in (item.get("assignees") or [])],
        "labels": [slim_label(l) for l in (item.get("labels") or [])],
        "milestone": slim_milestone(item.get("milestone")),
        "comments": item.get("comments") or 0,
        "body": item.get("body") or "",
        "html_url": item.get("html_url"),
        "is_pr": bool(pr.get("url")),
        "issue_comments": comments or [],
    }


def map_commit(item: dict, files: list | None = None, fetched: bool = False) -> dict:
    """把 GitHub 提交条目映射成镜像条目。

    ``fetched`` 与 ``files`` 是**两个独立事实**，不能互相推导：
      · ``files`` 是文件 diff 清单，``None`` 表示「没查过」，``[]`` 表示
        「查过了、确实没有文件」；
      · ``fetched`` 表示「真打过 /commits/{sha}（或分支 compare 拿到了 diff）」。
    以前用 ``files is not None`` 反推 ``has_diff``，而 ``files`` 键又无条件写出，
    于是「没查过」被写成 ``files: []`` + ``has_diff: true``——空数组在 JS 里是
    truthy，查看器（gitgraph.js 的 ``!!node.files``）据此给每个 PR 提交都画上
    「有 diff」标记，点进去却是「文件变更 (0)」。
    """
    c = item.get("commit") or {}
    author = c.get("author") or {}
    committer = c.get("committer") or {}
    entry = {
        "sha": item.get("sha"),
        "html_url": item.get("html_url"),
        "message": c.get("message") or "",
        "author_name": author.get("name"),
        "author_email": author.get("email"),
        "author_date": author.get("date"),
        "committer_name": committer.get("name"),
        "committer_date": committer.get("date"),
        "author": slim_user(item.get("author")),
        "committer": slim_user(item.get("committer")),
        "parents": [p.get("sha") for p in (item.get("parents") or [])],
        "verified": (c.get("verification") or {}).get("verified"),
        "stats": item.get("stats") or {},
        # has_diff 只表示「真抓到过 diff」，不是「有 files 键」
        "has_diff": bool(fetched),
    }
    # files 键**只在真抓到 diff 时存在**：键存在 = 已有确定结果（可能是空列表），
    # 键缺失 = 没查过。查看器与增量复用判据都按这个语义读。
    if files is not None:
        entry["files"] = files
    return entry


def map_file(f: dict) -> dict:
    patch = f.get("patch") or ""
    # 截断超大 patch，避免 mirror 过大
    if len(patch) > 80_000:
        patch = patch[:80_000] + "\n... [patch 已截断] ..."
    return {
        "filename": f.get("filename"),
        "status": f.get("status"),
        "additions": f.get("additions") or 0,
        "deletions": f.get("deletions") or 0,
        "changes": f.get("changes") or 0,
        "sha": f.get("sha"),
        "patch": patch,
    }


def is_textish(path: str) -> bool:
    ext = Path(path).suffix.lower()
    if ext in BINARY_EXT:
        return False
    return True


def js_assign(name: str, payload) -> str:
    """生成 file:// 下可加载的 data/*.js"""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # 防止 </script> 注入
    body = body.replace("</", "<\\/")
    return f"window.GH_DATA=window.GH_DATA||{{}};window.GH_DATA.{name}={body};\n"


def parse_data_js(path: Path, name: str):
    """从 data/xxx.js 解析出 Python 对象（增量导出用）。"""
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return None
    marker = f"window.GH_DATA.{name}="
    i = text.find(marker)
    if i < 0:
        return None
    body = text[i + len(marker):].strip()
    if body.endswith(";"):
        body = body[:-1].rstrip()
    body = body.replace("<\\/", "</")
    try:
        return json.loads(body)
    except Exception:
        return None


def load_previous_export(out: Path) -> dict:
    """读取已有导出包里的 data/*.js，用于增量合并。"""
    data_dir = out / "data"
    prev: dict = {}
    if not data_dir.is_dir():
        return prev
    for name in ("meta", "prs", "issues", "commits", "tags", "releases", "files", "branches", "graph"):
        p = data_dir / f"{name}.js"
        if p.exists():
            val = parse_data_js(p, name)
            if val is not None:
                prev[name] = val
    return prev


def load_asset_index(out: Path) -> dict:
    """assets/.index.json: path -> blob sha

    读失败不抛（索引坏了不该让整轮导出失败），但**必须留痕**：旧实现静默
    返回 {}，用户看到的是「图片全部重下」而日志里一个字都没有，无从判断
    是索引坏了还是仓库换了。
    """
    p = out / "assets" / ".index.json"
    try:
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
            log(f"  [warn] 资产索引格式异常（不是对象），本轮按空索引处理: {p}")
    except Exception as e:
        log(f"  [warn] 资产索引读取失败，本轮按空索引处理: {e}")
    return {}


def save_asset_index(out: Path, index: dict) -> bool:
    """写 assets/.index.json，成功返回 True。

    写失败必须如实返回 False：索引写不进去，下一轮会把所有图片重下一遍，
    多花几百次请求。调用方不因此改变导出流程（图片已经落盘，包是完整的），
    但要能在日志里看到原因。
    """
    try:
        p = out / "assets" / ".index.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(index, ensure_ascii=False, indent=0), encoding="utf-8")
        return True
    except Exception as e:
        log(f"  [warn] 资产索引写盘失败（下轮将重下图片）: {e}")
        return False


def download_repo_images(
    repo: str,
    token: str,
    tree: list,
    out: Path,
    max_bytes: int = 2_000_000,
    prev_index: dict | None = None,
    stage: str = "",
) -> tuple[int, int]:
    """把仓库里的图片落到 out/assets。返回 (新下载, 跳过复用)。

    ``stage`` 非空时按该阶段名上报进度；total 为筛选后的图片总数，
    命中复用的也计入 done，保证纯增量全命中时进度条照常走完。
    """
    assets_dir = out / "assets"
    assets_dir.mkdir(exist_ok=True)
    # **必须从磁盘上的索引起手，不能只用传入的 prev_index**：
    # `finally` 里会把这个 dict 整个写回 `.index.json`。若只从 prev_index 起手，
    # 调用方没传（或传了空）时会把上一轮已下的记录全部抹掉，那些图下一轮就要
    # 重下——而 assets 目录里其实还有文件。实测：中断一轮之后再导出，
    # 上一轮下好的图全部重下。
    index = load_asset_index(out)
    if prev_index:
        index.update(prev_index)
    n_new = 0
    n_skip = 0
    # 先筛出候选，拿到分母
    candidates = []
    for t in tree:
        path = t.get("path") or ""
        if t.get("type") != "blob":
            continue
        if Path(path).suffix.lower() not in IMAGE_EXT or (t.get("size") or 0) > max_bytes:
            continue
        if any(path.startswith(p) for p in SKIP_DIR_PREFIX):
            continue
        candidates.append(t)
    if stage:
        stage_begin(stage, len(candidates))
    throttle = make_throttle(1)
    try:
        # 1) 串行分拣：命中复用的先结算，其余进待下载列表（拿到准确分母）
        todo = []
        done_n = 0
        for t in candidates:
            check_cancel()   # 放在命中复用的 continue 之前：中断不必等缓存扫描完
            path = t.get("path") or ""
            sha = t.get("sha") or ""
            rel = asset_rel(path)
            dst = assets_dir / rel
            if (
                index.get(path) == sha
                and dst.exists()
                and dst.stat().st_size > 0
            ):
                n_skip += 1
                done_n += 1
                if stage and throttle(stage, done_n, len(candidates)):
                    progress(stage, done_n, len(candidates), path)
                continue
            todo.append(t)

        # 2) 并行取字节。**只取字节，不写盘**——导出全程必须只有一个写者，
        #    子线程写文件会在中断时留下半个文件，也会让 assets/.index.json
        #    与磁盘上的实际文件对不上。
        if todo:
            def _fetch_image(t):
                raw, _ = http_get(t["url"], token, accept="application/vnd.github.raw")
                return raw if isinstance(raw, bytes) else str(raw).encode(
                    "utf-8", errors="replace")

            def _on_image(_idx, t, data):
                nonlocal n_new, done_n
                path = t.get("path") or ""
                sha = t.get("sha") or ""
                if data is not None:
                    # 主线程落盘：唯一的写者
                    dst = assets_dir / asset_rel(path)
                    try:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_bytes(data)
                        index[path] = sha
                        n_new += 1
                    except Exception as e:  # noqa: BLE001
                        log(f"  [warn] 图片 {path} 写盘失败: {e}")
                done_n += 1
                if stage and throttle(stage, done_n, len(candidates)):
                    progress(stage, done_n, len(candidates), path)
                elif not stage and n_new and n_new % 20 == 0:
                    log(f"  图片资源: {n_new}")

            parallel_map(_fetch_image, todo, what="图片资源", on_done=_on_image)
    finally:
        # 被中断时也要落盘：已下载的图下一轮才能命中复用，否则全部重下
        if not save_asset_index(out, index):
            _INDEX_SAVE_FAILED["n"] += 1
    log(f"  图片资源: 新下 {n_new}, 复用 {n_skip}")
    return n_new, n_skip


# 正文外链图片（PR/Issue/Release）下载上限，与仓库树图片一致
BODY_IMAGE_MAX_BYTES = 2_000_000

# Content-Type → 扩展名（user-attachments 等 URL 往往无后缀）
CTYPE_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "image/bmp": ".bmp",
    "image/x-icon": ".ico",
    "image/vnd.microsoft.icon": ".ico",
}

# 仅对这些域名附带 Token（禁止把 GitHub Token 发给第三方 CDN）
GITHUB_ASSET_HOSTS = (
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "user-images.githubusercontent.com",
    "objects.githubusercontent.com",
    "githubusercontent.com",
    "githubassets.com",
)

MD_IMAGE_RE = re.compile(
    r"!\[[^\]]*\]\(\s*(?:<([^>]+)>|([^)\s]+))\s*\)",
    re.I,
)
HTML_IMG_SRC_RE = re.compile(
    r"<img\b[^>]*\bsrc\s*=\s*[\"']([^\"']+)[\"']",
    re.I,
)

# GitHub 粘贴附件：markdown 里是 github.com/user-attachments/assets/<uuid>
# 私有库对该直链即使带 PAT 也常返回 404，需经 GraphQL bodyHTML 解析成
# private-user-images.githubusercontent.com/...?jwt=... 再下载
USER_ATTACHMENTS_RE = re.compile(
    r"^https?://github\.com/user-attachments/assets/",
    re.I,
)
HTML_SRC_ANY_RE = re.compile(r"src=[\"'](https?://[^\"']+)[\"']", re.I)


def _is_github_asset_host(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in GITHUB_ASSET_HOSTS)


def is_user_attachments_url(url: str) -> bool:
    return bool(url) and bool(USER_ATTACHMENTS_RE.match(url.strip()))


def _url_match_keys(url: str) -> list[str]:
    """用于把 markdown 原始 URL 与 bodyHTML 解析后的 CDN URL 对齐。"""
    bare = (url or "").split("?")[0].split("#")[0].rstrip("/")
    last = bare.rsplit("/", 1)[-1].lower()
    if not last:
        return []
    keys = [last]
    stem = last.split(".")[0]
    if len(stem) >= 8:
        keys.append(stem)
    return keys


def _html_unescape(s: str) -> str:
    return (
        (s or "")
        .replace("&amp;", "&")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )


def graphql_post(token: str, query: str, variables: dict | None = None) -> dict:
    """调用 GitHub GraphQL；失败抛异常。"""
    payload: dict = {"query": query}
    if variables:
        payload["variables"] = variables
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Mirror_export/{VERSION}",
        "Content-Type": "application/json",
        # 同 http_get：GraphQL 响应同样支持 gzip，解压走 _gzip_decode
        "Accept-Encoding": "gzip",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{API}/graphql", data=data, headers=headers, method="POST")
    last_err = None
    for attempt in range(MAX_RETRIES):
        check_cancel()   # 与 http_get 同口径：每次尝试前可退出
        try:
            # 同 http_get：整次请求走可放弃通道，中断时立刻返回
            body, resp_headers = _io_call(lambda r=req: _fetch_once(r, 60), "graphql")
            body = _gzip_decode(body, resp_headers)
            obj = json.loads(body.decode("utf-8"))
            if obj.get("errors"):
                msgs = "; ".join(str(e.get("message") or e) for e in obj["errors"][:3])
                raise RuntimeError(f"GraphQL errors: {msgs}")
            return obj
        except urllib.error.HTTPError as e:
            last_err = e   # 与 http_get 同口径：会 continue 的分支先更新 last_err
            if e.code in (403, 429):
                wait = _rate_limit_wait(e.headers)
                if wait is None:
                    raw_probe = _read_error_body(e, "graphql")
                    detail = _gzip_decode(raw_probe, dict(e.headers or {}), strict=False).decode(
                        "utf-8", errors="replace")[:300]
                    if not _looks_like_rate_limit(detail):
                        raise RuntimeError(
                            f"GraphQL HTTP {e.code}{_http_error_hint(e.code)}: {detail}"
                        ) from e
                    wait = 60.0
                    log(f"  [rate-limit] GraphQL HTTP {e.code}"
                        f"（无 Retry-After / Reset），按 {wait:.0f}s 退避 ...")
                else:
                    log(f"  [rate-limit] GraphQL HTTP {e.code}"
                        f"（{wait:.0f}s 后恢复），本轮先等 "
                        f"{min(wait, RATE_LIMIT_NAP_MAX):.0f}s ...")
                _rate_limit_backoff(wait)
                continue
            if e.code >= 500:
                _sleep(BACKOFF ** attempt)
                continue
            raw_detail = _read_error_body(e, "graphql")
            detail = _gzip_decode(raw_detail, dict(e.headers or {}), strict=False).decode(
                "utf-8", errors="replace")[:300]
            raise RuntimeError(
                f"GraphQL HTTP {e.code}{_http_error_hint(e.code)}: {detail}"
            ) from e
        except urllib.error.URLError as e:
            # 与 http_get 同口径：可继续的降级留一行痕迹。
            last_err = e
            log(f"  [warn] GraphQL 连接失败（第 {attempt + 1}/{MAX_RETRIES} 次），重试: "
                f"{type(e).__name__}: {e}")
            _sleep(BACKOFF ** attempt)
        except GzipDecodeError as e:
            # 与 http_get 同一修法：坏流要能被重试，而不是变成 UnicodeDecodeError。
            last_err = e
            log(f"  [warn] GraphQL 响应解压失败（第 {attempt + 1}/{MAX_RETRIES} 次），重试: {e}")
            _sleep(BACKOFF ** attempt)
        except (http.client.HTTPException, OSError) as e:
            # 与 http_get 同一漏洞、同一修法：IncompleteRead 等传输层中断
            # 既不是 HTTPError 也不是 URLError，以前会直接冒泡打死整轮检查。
            # 顺序同样必须排在 HTTPError / URLError 之后。
            last_err = e
            log(f"  [warn] GraphQL 连接中断（第 {attempt + 1}/{MAX_RETRIES} 次），重试: "
                f"{type(e).__name__}: {e}")
            _sleep(BACKOFF ** attempt)
    code = getattr(last_err, "code", None)
    raise RuntimeError(
        f"GraphQL 请求失败{_http_error_hint(code)}: "
        f"{_transport_hint(last_err)}{last_err}"
    )


def map_html_to_aliases(htmls: list, pending: set, aliases: dict) -> None:
    """用 bodyHTML 中的 <img src> 解析 pending 里的原始 URL → 可下载 CDN URL。"""
    if not pending:
        return
    srcs = []
    for html in htmls:
        if not html:
            continue
        for m in HTML_SRC_ANY_RE.finditer(html):
            src = _html_unescape(m.group(1))
            if src:
                srcs.append(src)
    if not srcs:
        return
    for orig in list(pending):
        keys = _url_match_keys(orig)
        for src in srcs:
            low = src.lower()
            if any(k in low for k in keys):
                aliases[orig] = src
                pending.discard(orig)
                break


def _batched(seq: list, n: int):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def resolve_attachment_aliases(repo: str, prs: list, issues: list, releases: list, token: str) -> dict:
    """GraphQL bodyHTML：把 user-attachments 等 404 直链解析成可下载 URL。

    返回 {markdown原始URL: 实际下载URL}。image_map 的键仍使用原始 URL。
    """
    aliases: dict[str, str] = {}
    if not token:
        return aliases
    owner, _, name = repo.partition("/")
    if not owner or not name:
        return aliases

    pending: set[str] = set()

    def texts_attachment_urls(texts: list) -> set:
        own = set()
        for t in texts:
            for u in extract_md_image_urls(t or ""):
                if is_user_attachments_url(u):
                    own.add(u)
        return own

    pr_need = []
    for p in prs or []:
        texts = [p.get("body") or ""] + [c.get("body") or "" for c in (p.get("issue_comments") or [])]
        own = texts_attachment_urls(texts)
        if own:
            pr_need.append(p.get("number"))
            pending |= own

    iss_need = []
    for i in issues or []:
        texts = [i.get("body") or ""] + [c.get("body") or "" for c in (i.get("issue_comments") or [])]
        own = texts_attachment_urls(texts)
        if own:
            iss_need.append(i.get("number"))
            pending |= own

    rel_need = []
    for r in releases or []:
        own = texts_attachment_urls([r.get("body") or ""])
        if own:
            tag = r.get("tag_name") or r.get("name") or ""
            if tag:
                rel_need.append(tag)
                pending |= own

    if not pending:
        return aliases
    log(f"  GraphQL 解析附件直链: pending={len(pending)}, prs={len(pr_need)}, issues={len(iss_need)}, releases={len(rel_need)}")

    def _comment_htmls(kind: str, ids: list) -> None:
        """按 kind 拉 bodyHTML + 评论 bodyHTML，最多两页（100 + 100）。

        旧实现只取 `comments(first: 100)`，第 101 条往后的附件永远解析不到：
        那些图片在私有库里是 404 直链，解析不到就等于裂图，而日志只说
        「仍未解析 N」——用户完全不知道是被 100 条截断的。翻到第二页能把
        绝大多数长讨论盖住；两页仍是上限，超出部分会在日志里如实说明。
        """
        alias_pre = "p" if kind == "pullRequest" else "i"
        node_key = "pullRequest" if kind == "pullRequest" else "issue"
        for batch in _batched([n for n in ids if n is not None], 8):
            cursors: dict = {}
            still_more: set = set()   # 第二页仍 hasNextPage 的编号
            for page in (1, 2):
                parts = []
                for n in batch:
                    after = cursors.get(n)
                    if page > 1 and not after:
                        continue   # 第一页已经到底，不用再问
                    after_arg = f', after: {json.dumps(after)}' if after else ""
                    parts.append(
                        f"{alias_pre}{n}: {node_key}(number: {int(n)}) "
                        f"{{ bodyHTML comments(first: 100{after_arg}) "
                        f"{{ pageInfo {{ hasNextPage endCursor }} nodes {{ bodyHTML }} }} }}"
                    )
                if not parts:
                    break
                q = (f'query {{ repository(owner: {json.dumps(owner)}, '
                     f'name: {json.dumps(name)}) {{ {" ".join(parts)} }} }}')
                try:
                    obj = graphql_post(token, q)
                except Exception as e:
                    log(f"  [warn] GraphQL {node_key} 附件解析失败: {e}")
                    break
                repo_data = ((obj.get("data") or {}).get("repository") or {})
                for n in batch:
                    node = repo_data.get(f"{alias_pre}{n}") or {}
                    htmls = [node.get("bodyHTML") or ""]
                    comments = node.get("comments") or {}
                    for c in (comments.get("nodes") or []):
                        htmls.append(c.get("bodyHTML") or "")
                    map_html_to_aliases(htmls, pending, aliases)
                    info = comments.get("pageInfo") or {}
                    has_next = bool(info.get("hasNextPage") and info.get("endCursor"))
                    if page == 1 and has_next:
                        cursors[n] = info["endCursor"]
                    else:
                        cursors.pop(n, None)
                        if page == 2 and has_next:
                            still_more.add(n)
                if page == 1 and cursors:
                    log(f"  GraphQL {node_key} 评论超过 100 条，翻第二页: {len(cursors)} 个")
                if not cursors:
                    break
            if still_more:
                # 两页都满了，说明还有没解析到的评论——必须说出来，
                # 否则用户只会看到「仍未解析 N」却不知道是被上限截断的。
                log(f"  [warn] GraphQL {node_key} 评论超过 200 条，"
                    f"其余附件未解析: {len(still_more)} 个")

    _comment_htmls("pullRequest", pr_need)
    _comment_htmls("issue", iss_need)

    if rel_need:
        q = (
            f'query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) '
            f'{{ releases(first: 50, orderBy: {{field: CREATED_AT, direction: DESC}}) '
            f'{{ nodes {{ tagName descriptionHTML }} }} }} }}'
        )
        try:
            obj = graphql_post(token, q)
            nodes = (((obj.get("data") or {}).get("repository") or {}).get("releases") or {}).get("nodes") or []
            by_tag = {n.get("tagName"): n.get("descriptionHTML") or "" for n in nodes}
            for tag in rel_need:
                map_html_to_aliases([by_tag.get(tag) or ""], pending, aliases)
        except Exception as e:
            log(f"  [warn] GraphQL Release 附件解析失败: {e}")

    log(f"  GraphQL 附件别名: 已解析 {len(aliases)}，仍未解析 {len(pending)}")
    return aliases


def extract_md_image_urls(text: str) -> list[str]:
    """从 markdown / HTML 正文抽取图片 URL（保持顺序、去重）。

    先去掉 fenced code 与 inline code，避免下载示例代码里的假 URL。
    """
    if not text:
        return []
    cleaned = re.sub(r"```[\s\S]*?```", "\n", text)
    cleaned = re.sub(r"~~~[\s\S]*?~~~", "\n", cleaned)
    cleaned = re.sub(r"`[^`\n]+`", "\n", cleaned)
    found = []
    for m in MD_IMAGE_RE.finditer(cleaned):
        u = (m.group(1) or m.group(2) or "").strip()
        if u:
            found.append(u)
    for m in HTML_IMG_SRC_RE.finditer(cleaned):
        u = (m.group(1) or "").strip()
        if u:
            found.append(u)
    seen = set()
    out = []
    for u in found:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def collect_body_image_urls(prs: list, issues: list, releases: list) -> list[str]:
    """汇总 PR/Issue 评论与 Release 正文中的图片 URL。"""
    texts = []
    for p in prs or []:
        texts.append(p.get("body") or "")
        for c in p.get("issue_comments") or []:
            texts.append(c.get("body") or "")
    for i in issues or []:
        texts.append(i.get("body") or "")
        for c in i.get("issue_comments") or []:
            texts.append(c.get("body") or "")
    for r in releases or []:
        texts.append(r.get("body") or "")
    urls: list[str] = []
    seen = set()
    for t in texts:
        for u in extract_md_image_urls(t):
            if u not in seen:
                seen.add(u)
                urls.append(u)
    return urls


def resolve_repo_image_url(url: str, repo: str, tree_image_paths: list[str]) -> str | None:
    """绝对 raw/blob URL 若指向仓库树内图片，返回 assets 相对路径，避免重复下载。"""
    if not url or url.startswith("data:"):
        return None
    if not _is_github_asset_host(url):
        return None
    bare = url.split("?")[0].split("#")[0]
    bare = urllib.parse.unquote(bare)
    repo_l = repo.lower()
    if repo_l not in bare.lower():
        return None
    for path in sorted(tree_image_paths, key=len, reverse=True):
        if bare.endswith("/" + path) or bare.endswith("/" + path.replace(" ", "%20")):
            return asset_rel(path)
    return None


def sniff_image_ext(data: bytes) -> str:
    """按文件头猜测图片扩展名。"""
    if not data:
        return ""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return ".gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith(b"BM"):
        return ".bmp"
    head = data[:200].lstrip().lower()
    if head.startswith(b"<?xml") or head.startswith(b"<svg"):
        return ".svg"
    return ""


def guess_ext_from_url_ct(url: str, ctype: str) -> str:
    path = urllib.parse.urlparse(url).path
    ext = Path(path).suffix.lower()
    if ext in IMAGE_EXT:
        return ext
    ctype = (ctype or "").split(";")[0].strip().lower()
    return CTYPE_EXT.get(ctype, "")


def body_image_rel(url: str, ext: str) -> str:
    h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    if not ext.startswith("."):
        ext = ("." + ext) if ext else ".img"
    return f"externals/{h}{ext}"


def _is_size_limit_error(err: BaseException) -> bool:
    """是不是「图片超过大小上限」这种确定性失败。

    为什么不用异常类型：上限是在 `_fetch_image_once` 里 `raise RuntimeError(...)`
    抛的，与「网络失败」同一个类型；按消息判定虽然不优雅，但比引入新异常类型
    去改 `_fetch_image_once` 的两处 raise 更小、更不容易漏改调用方。
    """
    return isinstance(err, RuntimeError) and "超过大小上限" in str(err)


def fetch_image_bytes(url: str, token: str, max_bytes: int, timeout: int = 30) -> tuple[bytes, str]:
    """下载图片字节；仅 GitHub 系域名带 Token（URL 已含 jwt 时不附带）。

    返回 (data, content-type)。失败时短暂退避重试。
    """
    headers = {
        "User-Agent": f"Mirror_export/{VERSION}",
        "Accept": "image/*,*/*;q=0.8",
    }
    if token and _is_github_asset_host(url) and "jwt=" not in url.lower():
        headers["Authorization"] = f"Bearer {token}"
    last_err = None
    for attempt in range(3):
        check_cancel()   # 注意：下面的 `except Exception` 接不住 ExportCancelled（BaseException）
        req = urllib.request.Request(url, headers=headers)
        try:
            # 整次「连接 + 分块读满」走可放弃通道：图片下载常卡在 CDN 上，
            # 不包这一层的话点中断还是要等满 timeout
            return _io_call(
                lambda r=req, t=timeout: _fetch_image_once(r, t, max_bytes),
                url,
            )
        except urllib.error.HTTPError as e:
            if e.code >= 500 and attempt < 2:
                _sleep(BACKOFF ** attempt)
                last_err = e
                continue
            raise
        except Exception as e:
            # 「超过大小上限」是**确定性失败**：同一个 URL 再拉三次，长度还是那个长度，
            # 重试只会白等 1s + 2s 并把重试次数耗在一个改不了的结果上。
            # 直接上抛，由调用方记一条 [warn] 跳过该图。
            if _is_size_limit_error(e):
                raise
            if attempt < 2:
                _sleep(1.0 * (attempt + 1))
                last_err = e
                continue
            raise RuntimeError(f"下载失败 {url}: {e}") from e
    raise RuntimeError(f"下载失败 {url}: {last_err}")


def _fetch_image_once(req, timeout: float, max_bytes: int) -> tuple[bytes, str]:
    """单次图片下载：连接 + 分块读完，整体作为一次可放弃 IO。"""
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = resp.headers.get("Content-Type", "") or ""
        cl = resp.headers.get("Content-Length")
        if cl:
            try:
                if int(cl) > max_bytes:
                    raise RuntimeError(f"超过大小上限 {max_bytes}")
            except ValueError:
                pass
        chunks = []
        got = 0
        while True:
            chunk = resp.read(64 * 1024)
            if not chunk:
                break
            got += len(chunk)
            if got > max_bytes:
                raise RuntimeError(f"超过大小上限 {max_bytes}")
            chunks.append(chunk)
        return b"".join(chunks), ctype


def download_body_images(
    urls: list[str],
    token: str,
    out: Path,
    repo: str,
    tree_image_paths: list[str],
    prev_index: dict | None = None,
    reuse: bool = True,
    max_bytes: int = BODY_IMAGE_MAX_BYTES,
    aliases: dict | None = None,
    stage: str = "",
) -> tuple[dict, int, int, int]:
    """下载 PR/Issue/Release 正文中的外链图片。

    返回 (image_map 原始URL→assets相对路径, 新下载, 复用, 失败/跳过)。
    增量键：assets/.index.json 中的 ``ext:<url>``（键为 markdown 原始 URL）。
    ``aliases``：原始 URL → 实际可下载地址（如 GraphQL 解析出的 private-user-images）。
    保存时合并磁盘上已有键，避免覆盖树图片的 path→sha。
    """
    assets_dir = out / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    index = load_asset_index(out)
    if prev_index:
        index.update(prev_index)
    image_map: dict[str, str] = {}
    aliases = aliases or {}
    n_new = 0
    n_skip = 0
    n_fail = 0

    # 进度分母：可下载的绝对 URL（跳过 data: 与相对路径）
    targets = [
        u for u in urls
        if u and not u.startswith("data:") and re.match(r"^https?://", u, re.I)
    ]
    if stage:
        stage_begin(stage, len(targets))
    throttle = make_throttle(1)
    try:
        # 1) 串行分拣：树内已有 / 命中复用的先结算，其余进待下载列表
        todo = []          # [(url, fetch_url)]
        done_n = 0
        for url in targets:
            check_cancel()   # 命中复用 / 映射的 continue 之前
            # 仓库树内已有 → 直接映射，不重复下载
            local = resolve_repo_image_url(url, repo, tree_image_paths)
            if local:
                image_map[url] = local
                n_skip += 1
                done_n += 1
                if stage and throttle(stage, done_n, len(targets)):
                    progress(stage, done_n, len(targets), url[:80])
                continue
            key = f"ext:{url}"
            rel = index.get(key) if reuse else None
            if isinstance(rel, str) and rel:
                dst = assets_dir / rel
                if dst.exists() and dst.stat().st_size > 0:
                    image_map[url] = rel
                    n_skip += 1
                    done_n += 1
                    if stage and throttle(stage, done_n, len(targets)):
                        progress(stage, done_n, len(targets), url[:80])
                    continue
            todo.append((url, aliases.get(url) or url))

        # 2) 并行取字节（只取不写）；3) 主线程落盘
        if todo:
            def _fetch_body_image(pair):
                url, fetch_url = pair
                data, ctype = fetch_image_bytes(fetch_url, token, max_bytes)
                return url, fetch_url, data, ctype

            def _on_body_image(_idx, pair, result):
                nonlocal n_new, n_fail, done_n
                url = pair[0]
                if result is None:
                    n_fail += 1
                    done_n += 1
                    if stage and throttle(stage, done_n, len(targets)):
                        progress(stage, done_n, len(targets), url[:80])
                    return
                url, fetch_url, data, ctype = result
                if not data:
                    n_fail += 1
                else:
                    ext = (guess_ext_from_url_ct(fetch_url, ctype)
                           or guess_ext_from_url_ct(url, ctype)
                           or sniff_image_ext(data) or ".png")
                    rel = body_image_rel(url, ext)
                    dst = assets_dir / rel
                    try:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_bytes(data)
                        index[f"ext:{url}"] = rel
                        image_map[url] = rel
                        n_new += 1
                    except Exception as e:  # noqa: BLE001
                        n_fail += 1
                        log(f"  [warn] 正文图片写盘失败 {url[:100]}: {e}")
                done_n += 1
                if stage and throttle(stage, done_n, len(targets)):
                    progress(stage, done_n, len(targets), url[:80])
                elif not stage and n_new and n_new % 20 == 0:
                    log(f"  正文图片: {n_new}")

            parallel_map(_fetch_body_image, todo, what="正文图片",
                         on_done=_on_body_image)

    finally:
        # 被中断时也要落盘：已下载的正文图下一轮才能命中复用
        if not save_asset_index(out, index):
            _INDEX_SAVE_FAILED["n"] += 1
    log(f"  正文图片: 新下 {n_new}, 复用 {n_skip}, 失败/跳过 {n_fail}, 映射 {len(image_map)}")
    return image_map, n_new, n_skip, n_fail


def app_root() -> Path:
    """脚本运行时为源码目录；打包为 exe 时为解包资源目录或 exe 旁目录。"""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass and (Path(meipass) / "viewer").is_dir():
            return Path(meipass)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp"}


def copy_viewer(viewer_src: Path, out: Path) -> None:
    # 新增 viewer 文件时必须登记到这里，否则导出包会缺文件、内网打开报错
    for rel in ("index.html", "css/app.css", "js/app.js", "js/gitgraph.js"):
        src = viewer_src / rel
        if not src.exists():
            raise FileNotFoundError(f"缺少 viewer 文件: {src}")
        dst = out / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())


# 总览根目录需要的文件：(viewer 内的源路径, 根目录内的目标路径)。
# hub/index.html 铺到根目录，其余放 hub/ 下；app.css 复用项目页那一份，
# 让总览与项目页共用同一套尺寸定义（总览另抄一份必然分叉）。
# 总览根目录需要的文件：(viewer 内的源路径, 根目录内的目标路径)。
# 系统文件统一放在 _hub/ 下：下划线前缀让它与项目文件夹在资源管理器里分得开
# （Windows 里 "_" 会排在字母项目之前），避免"一堆项目里掺着一个 hub"的观感。
HUB_DIR = "_hub"
HUB_VIEWER_FILES = (
    ("hub/index.html", "index.html"),
    ("hub/hub.css", HUB_DIR + "/hub.css"),
    ("hub/hub.js", HUB_DIR + "/hub.js"),
    ("css/app.css", HUB_DIR + "/app.css"),
)

# 总览入口页的版本戳。改 viewer/hub/ 下任何文件、或改变入口页的引用结构时，
# **必须同时改这个数字**：导出时发现根目录里的戳不一致就会覆盖旧入口页。
# 只用来判断"入口页要不要更新"，与项目包自身的导出版本无关。
#   v1 → 静态资源收进 _hub/（原 hub/）
#   v2 → 仓库表改为等宽居中、表头改名 PR(open)/Issue(open)、去掉数量上限后缀
HUB_ASSET_VERSION = 2


def js_quote(s: str) -> str:
    """生成可安全嵌进 JS 字面量的字符串（同时防 </script> 提前闭合）。"""
    body = json.dumps(s, ensure_ascii=False)
    return body.replace("</", "<\\/")


def read_hub_order(path: Path) -> list:
    """读出 repos.js 里已有的项目清单；文件不存在或损坏都按空清单处理。

    返回的是**文件夹名**列表（相对总览根目录），保持原有顺序。
    匹配 `window.GH_HUB.order` 时**允许等号两侧有空格**：写出的文件是
    `window.GH_HUB.order = [`，若这里按无空格精确匹配，第二次导出就会读不回来、
    把已有项目全部抹掉（单测 test_same_repo_twice_not_duplicated 抓到过）。
    """
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return []
    m = re.search(r"window\.GH_HUB\.order\s*=\s*", text)
    if not m:
        return []
    body = text[m.end():].strip()
    if body.endswith(";"):
        body = body[:-1].rstrip()
    try:
        val = json.loads(body)
    except Exception:
        return []
    if not isinstance(val, list):
        return []
    return [x for x in val if isinstance(x, str)]


def read_hub_version(hub_root: Path) -> dict:
    """读出总览根目录里的版本戳；缺失或损坏一律当作「过旧」。

    损坏必须按过旧处理：返回空 dict 会让调用方以 version=0 判为需要升级，
    从而重新铺一遍入口页——这比"因为一个坏文件就永远不升级"更合理。
    """
    p = Path(hub_root) / HUB_DIR / "version.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def write_hub_root(
    hub_root: Path,
    viewer_src: Path,
    folder: str,
    asset_version: int | None = None,
) -> Path:
    """在总览根目录铺好入口页并登记本项目，返回根目录路径。

    覆盖策略（带版本戳）：
    * 每次成功导出都会在 ``_hub/version.json`` 写下 ``HUB_ASSET_VERSION``。
    * 入口页与静态资源**只在版本戳不一致时**才覆盖。这样：
      - 同版本重跑导出：不碰它们，用户手工改过的入口页得以保留；
      - viewer/hub/ 升级后改了 ``HUB_ASSET_VERSION``：自动覆盖成新版；
      - 老目录没有戳：视为过旧，直接升到当前版本。
    * 同版本但**目标文件缺失**（用户误删 / 拷包漏文件）：只补缺的那几个，
      不整块重铺——入口页可能被用户改过，补一个 css 不该把改动冲掉。
      版本戳在这种情况不重写（版本没变）。
    * ``repos.js`` 与版本无关，永远走「读旧 → 追加 → 原子替换」。
    * ``folder`` 是项目文件夹在根目录下的相对名（可含子目录，用 / 分隔）。
    """
    hub_root = Path(hub_root)
    hub_root.mkdir(parents=True, exist_ok=True)
    want = HUB_ASSET_VERSION if asset_version is None else int(asset_version)

    current = read_hub_version(hub_root).get("version")
    need_all = not isinstance(current, int) or current != want

    # 版本戳只说明「上次铺过」，不说明「现在还齐」。用户手滑删掉 _hub/hub.js、
    # 或者拷贝时漏了一个文件，版本号仍然相符，旧逻辑就再也不补——总览页直接
    # 白屏或没样式，而导出日志一切正常。这里额外校验每个目标文件是否真的在。
    #
    # 注意补的**只是缺的那几个**：同版本下用户可能手改过入口页，整块重铺会
    # 把他的改动冲掉（「同版本不碰入口页」这条承诺不能被一次补文件推翻）。
    missing: list[str] = []
    if not need_all:
        missing = [d for _s, d in HUB_VIEWER_FILES if not (hub_root / d).is_file()]
        if missing:
            log(f"  [warn] 总览静态资源缺失，重新铺开: {', '.join(missing)}")

    # 1) 入口页与静态资源：版本不符写全部，版本相符但缺文件只补缺的
    #    （清单只有 HUB_VIEWER_FILES 一处）
    if need_all or missing:
        for src_rel, dst_rel in HUB_VIEWER_FILES:
            if not need_all and dst_rel not in missing:
                continue
            src = viewer_src / src_rel
            if not src.exists():
                raise FileNotFoundError(f"缺少 viewer 文件: {src}")
            dst = hub_root / dst_rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())

        if need_all:
            # 2) 升到新布局后清理旧 hub/ 目录（旧版把静态资源放在这里）。
            #    只删我们自己生成的那几个文件名，不整目录递归删除——
            #    万一用户往 hub/ 里放过自己的东西，不能连带删掉。
            old_dir = hub_root / "hub"
            legacy = ("hub.css", "hub.js", "app.css")
            if old_dir.is_dir():
                for name in legacy:
                    f = old_dir / name
                    if f.is_file():
                        try:
                            f.unlink()
                        except OSError:
                            pass
                try:
                    old_dir.rmdir()   # 只有空目录才会成功
                except OSError:
                    pass

            # 3) 原子写版本戳
            stamp = hub_root / HUB_DIR / "version.json"
            stamp.parent.mkdir(parents=True, exist_ok=True)
            tmp = stamp.with_name("version.json.tmp")
            tmp.write_text(
                json.dumps({"version": want, "files": [d for _s, d in HUB_VIEWER_FILES]},
                           ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp, stamp)

    # 4) 清单：读旧 → 追加（已存在则不重复）→ 原子替换
    repos_path = hub_root / "repos.js"
    order = read_hub_order(repos_path)
    normalized = str(folder).replace("\\", "/").strip("/")
    if normalized and normalized not in order:
        order.append(normalized)
    lines = [
        "window.GH_HUB = window.GH_HUB || {};",
        "window.GH_HUB.order = [",
    ]
    for i, name in enumerate(order):
        comma = "," if i < len(order) - 1 else ""
        lines.append(f"  {js_quote(name)}{comma}")
    lines.append("];")
    payload = "\n".join(lines) + "\n"

    tmp = repos_path.with_suffix(".js.tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, repos_path)   # 原子替换：并发写不会留下半个文件
    return hub_root


def asset_rel(path: str) -> str:
    """把仓库内路径转成 assets 下的相对路径（统一正斜杠）。

    注意**不能用** ``lstrip("./")``：它按字符集剥离，会把 ``.github/banner.png``
    开头的 ``.`` 也吃掉，得到 ``github/banner.png``；而查看器 mdSrc 的兜底只去掉
    真正的 ``./`` 前缀，仍去找 ``assets/.github/banner.png`` → 内网裂图。
    这里只剥真正的 ``./`` 前缀与开头的 ``/``，保留点目录。
    """
    rel = path.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.lstrip("/")
    return rel


def merge_image_map(prev_map: dict | None, new_map: dict | None, out: Path) -> dict:
    """把本轮正文图片映射与上一轮合并（新结果优先），避免整块覆盖丢历史。

    ``meta.image_map`` 是「原始 URL → assets 相对路径」。若每轮只写本轮结果，
    那么第二轮带 ``--no-assets``、或本轮收集到的 URL 集合为空（例如数量上限调小）时，
    映射会被清成 ``{}``，而 ``assets/externals`` 里的文件其实还在 —— 内网查看器
    拿不到映射就退回原始外链，正文图片全部裂图。

    合并时校验目标文件确实存在：缺失的旧映射不保留，避免指向已被清理的文件。
    """
    merged: dict = {}
    for url, rel in (prev_map or {}).items():
        if not isinstance(rel, str) or not rel:
            continue
        try:
            if (out / "assets" / rel).is_file():
                merged[url] = rel
        except OSError:
            continue
    for url, rel in (new_map or {}).items():
        if isinstance(rel, str) and rel:
            merged[url] = rel
    return merged


def build_meta_self_description(args, incremental: bool) -> dict:
    """把「这轮用了什么上限、开了哪些跳过选项」整理成 meta 里的自述块。

    只有记下这两块，全量检查（`fullcheck`）才能分清「撞上限导致的缺失」与
    「用户主动跳过的项」——否则一个 `--skip-details` 导出的包会被误报成
    「PR 详情不全」、`--no-assets` 的包会被误报成「图片全缺」。

    旧包没有这两块字段，检查侧一律记 `unknown`（而不是报缺）。
    取值全部走 `getattr` 兜底：GUI 传的是手搓的 `NS`，将来新增参数时可能漏字段，
    不能让一次导出因为「少个属性」直接 `AttributeError` 崩掉。
    """
    limits = {
        "prs": args.max_prs,
        "issues": args.max_issues,
        "commits": args.max_commits,
        "tags": args.max_tags,
        "branches": getattr(args, "max_branches", 100),
        "branch_commits": getattr(args, "max_branch_commits", 100),
        "branch_diffs": getattr(args, "max_branch_diffs", 30),
        "file_bytes": args.max_file_bytes,
    }
    options = {
        "skip_details": bool(getattr(args, "skip_details", False)),
        "no_assets": bool(getattr(args, "no_assets", False)),
        "include_contents": bool(getattr(args, "include_contents", True)),
        "no_branches": bool(getattr(args, "no_branches", False)),
        "incremental": bool(incremental),
    }
    return {"limits": limits, "options": options}


def comment_reuse_ok(kind: str, old: dict | None) -> bool:
    """增量复用时判断「上轮真的抓到评论了」。

    **这里是唯一一份判据实现**：`export()` 逐步复用它，`tests/test_export_reuse.py`
    也直接测它。判据写死在循环体里时无法单测，正是本 PR 修的两个缺陷能长期潜伏
    的直接原因（导出侧复用判据此前零测试覆盖）。

    两种 kind 必须用**不同的标记键**，原因不是风格而是事实：

    - ``kind="issue"``：``/issues`` 列表项**带** ``comments`` 字段，所以
      「上游说 0 条」是可靠信息，历史上据此写 ``comments_fetched=True`` 是对的。
    - ``kind="pr"``：``/pulls`` 列表项**没有** ``comments`` 字段（实测字段表里
      只有 comments_url / review_comment_url）。旧实现 `if comments > 0`
      恒假，走 else 写死 True —— 本机 99 个 PR 里 93 个是这种**假 true**，
      一条评论都没抓过。键名相同就永远命中复用，改判据也救不了，
      因此 PR 侧必须换新键，且**绝不认**旧的 ``comments_fetched``。

    两种 kind 都接受「上轮存下了非空评论数组」作为兜底证据（覆盖标记引入之前的
    老包）。都不再接受「上游计数为 0」作为免标记理由 —— 那会让旧条目永远
    补不上标记，与全量检查形成死循环。
    """
    if not isinstance(old, dict):
        return False
    if old.get("issue_comments"):
        return True
    if kind == "pr":
        return bool(old.get("pr_comments_fetched"))
    return bool(old.get("comments_fetched"))


def pr_files_done(old: dict | None) -> bool:
    """PR 的文件 diff 是否**确实**在手里。

    只看 ``files_fetched`` 会永不自愈：标记一旦落盘就是 True，之后无论
    ``files`` 被清空（早期版本 bug、手工改包、中断在写盘中间）还是本来就
    没写进去，判据都照样命中，那一轮就永远不再重抓。

    真实的 PR 不可能「改了 0 个文件」——GitHub 的 PR 至少有一个变更文件
    （空 PR 无法创建）。所以 ``files`` 为空一律判「没抓到」，本轮重抓一次。
    代价是极少数被上游回滚成空 diff 的 PR 每轮多 3 个请求，可接受。
    """
    return bool(isinstance(old, dict) and old.get("files"))


def release_compare_reuse_ok(old: dict | None, rel: dict, cur_head_sha: str | None,
                             incremental: bool) -> bool:
    """上轮的 release compare 能否直接复用（唯一实现，单测直接覆盖）。

    四个条件都必须成立：增量模式、上轮确实算过 compare、``published_at`` 未变、
    **head_sha 判据两边信息量对等**。

    最后一条是关键，也是本函数存在的理由：旧实现要求 ``cur_head_sha is not None``
    ——只要本轮拿不到 tag 指向的 sha 就强制重拉。而 ``cur_head_sha`` 来自
    ``tag_sha``，后者只覆盖 ``--max-tags`` 窗口内的 tag；release 的 tag 落在
    窗口外、或 tag 已被删除时**恒为 None**，于是那些 release 每一轮都重拉
    compare（每个 1~2 个请求），不是 PR.md 早先写的「一次性代价」。

    正确口径是「未知对未知可以复用」：

    · 本轮有 sha、上轮也有 → 必须相等（tag 被强推移动过就要重拉）；
    · 本轮有 sha、上轮没有 → 信息量变好了，重拉一次补齐（老包一次性代价）；
    · 本轮没有 sha → 无论如何都拿不到更好的结果，重拉是纯浪费，允许复用。
    """
    if not (incremental and isinstance(old, dict) and old.get("compare") is not None):
        return False
    if old.get("published_at") != rel.get("published_at"):
        return False
    old_head_sha = (old.get("compare") or {}).get("head_sha")
    if cur_head_sha is None:
        return True
    return old_head_sha == cur_head_sha


def pr_commits_done(old: dict | None) -> bool:
    """PR 的提交列表是否**确实**在手里。

    与 ``pr_files_done`` 同风格，但语义不同：PR 确实可能「只有 1 个提交」，
    却不可能「0 个提交」——所以「空列表」同样判「没抓到」。区分方式是
    ``pr_commits_fetched`` 标记：**有标记就信标记**（抓到 0 条也算已确认，
    与 comments 同口径），没标记的老包退回「列表非空即已抓」（旧版本从不
    写该标记，但确实写过 commits_list）。

    为什么需要这个判据：``pr_reuse_ok`` 此前只看 files + comments。PR commits
    抓取失败（``pr_commits=[]``、标记 False）的条目，只要 ``updated_at`` 没变
    就整条复用，``commits_list`` 永远是空、且没有任何提示——正是「失败 ≠ 空
    结果」禁止的那种固化。
    """
    if not isinstance(old, dict):
        return False
    if "pr_commits_fetched" in old:
        return bool(old.get("pr_commits_fetched"))
    return bool(old.get("commits_list"))


def pr_reuse_ok(old: dict | None, pr: dict, incremental: bool, skip_details: bool) -> bool:
    """整个 PR 条目能否整条复用（详情 + 评论都确认过、且 updated_at 未变）。"""
    return bool(
        incremental
        and not skip_details
        and isinstance(old, dict)
        and old.get("updated_at") == pr.get("updated_at")
        and pr_files_done(old)
        and pr_commits_done(old)
        and comment_reuse_ok("pr", old)
    )


def issue_reuse_ok(old: dict | None, item: dict, incremental: bool, skip_details: bool) -> bool:
    """整个 Issue 条目能否整条复用。"""
    return bool(
        incremental
        and not skip_details
        and isinstance(old, dict)
        and old.get("updated_at") == item.get("updated_at")
        and comment_reuse_ok("issue", old)
    )


# --- commit diff 增量判据（PR③ 从 export() 的闭包里提出来，与上面 *_reuse_ok 同一风格） ---


def commit_needs_diff(old: dict | None, skip_details: bool = False) -> bool:
    """该 commit 是否还需要（重新）抓取文件 diff。

    关键：必须区分「抓取失败 / 超出预算」与「抓到了，结果就是空」。
    旧实现只看 ``"files" in old``，而失败路径同样会写出 ``files: []``，
    于是失败被永久固化成「已完成」。PR③ 起历史条目会重新进入待补预算，
    但本条判据仍必须严格区分「没抓到」与「抓到了但没文件」。
    现在只有「明确标记过 has_diff」或「手里有非空文件列表」才算完成。

    **这里是唯一一份判据实现**：`export()` 与 `plan_commit_diffs()` 都复用它，
    `tests/test_commit_diff_parallel.py` 也直接测它。判据埋在闭包里时测试只能
    复刻一遍逻辑，复刻体与真实循环漂移时照样绿（PR③ 修的就是这个）。
    """
    if skip_details:
        return False
    if old is None:
        return True
    if old.get("has_diff") or old.get("files"):
        return False
    # 既无 files 键、又没标记 has_diff（含 files 为空）→ 上轮没真正抓到，本轮重试
    return True


def has_diff_done(old: dict | None) -> bool:
    if not old:
        return False
    return bool(old.get("has_diff") or old.get("files"))


def build_commit_entry(c: dict, old: dict | None, fetched_payload, needs_fetch: bool,
                       skip_details: bool = False) -> dict:
    """按「抓取结果」组装一条 commit 条目。

    `fetched_payload` 为 `None` 表示本轮没抓到（跳过 / 失败 / 超预算）——
    与「抓到了但结果为空」必须区分，这是 `files` 键存在与否的判据。

    并发改造：原实现直接在这里发请求并自增 `n_c_fetch`，开了并发后
    计数器有竞态（预算会超发）、`commits` 顺序也会乱。现在把「发请求」
    提到外面并行做，这里只做纯组装（无 IO、无共享状态）。
    """
    sha = c.get("sha")
    # 命中缓存且不需要补 diff → **原样返回旧对象**。
    # 这一条必须保留旧语义：重建会丢掉旧条目上「已有确定结果」的痕迹，
    # 让「有 diff 但文件列表恰好为空」被改写成「没抓过」。
    if not needs_fetch and old is not None and not commit_needs_diff(old, skip_details):
        return old
    files = []
    stats = {}
    fetched = fetched_payload is not None
    if fetched:
        files = [map_file(f) for f in (fetched_payload.get("files") or [])]
        stats = fetched_payload.get("stats") or {}
    elif old:
        files = old.get("files") or []
        stats = old.get("stats") or {}
    c2 = dict(c)
    c2["stats"] = stats
    entry = map_commit(c2, files if fetched else None, fetched=fetched)
    entry["has_diff"] = bool(fetched) or has_diff_done(old)
    if not fetched and old:
        if old.get("files") is not None:
            entry["files"] = old.get("files") or []
        if old.get("stats"):
            entry["stats"] = old.get("stats") or {}
        if has_diff_done(old):
            entry["has_diff"] = True
    # 本轮没真正抓到（失败 / 超预算）且缓存里也没有 → 删掉 files 键，
    # 让「files 键存在」严格表示「已拿到确定结果」，失败条目下轮才会被重试。
    if not fetched and not has_diff_done(old):
        entry.pop("files", None)
    return entry


def plan_commit_diffs(raw_commits: list, prev_commits: dict, budget,
                      skip_details: bool = False,
                      incremental: bool = True) -> dict:
    """串行分拣：本轮给哪些 commit 拉 diff。纯函数：不发请求、不读全局、不改入参。

    为什么抽出来：

      1. 「发几个请求、发哪几个」是配额与正确性的唯一闸口，必须能被单测直接调用。
         以前测试只能复刻一遍判据，复刻体与真实循环漂移时照样绿。
      2. 窗口 + 历史两条来源共用同一个预算，写在一处才能看清分配顺序：
         **窗口（新→旧）优先，历史（新→旧）拿剩余**。只按窗口定预算时，
         窗口外的历史条目永远补不上，`fullcheck` 的「调大 --max-commit-diffs
         再导一次」就成了空话（P1-1）。

    ``history`` 里是**已映射形状**的旧条目（``message`` 在顶层、``parents`` 是
    sha 字符串列表），与 window 里的原始 API 形状不同，不能混进同一个列表：
    ``map_commit()`` 会对 ``parents`` 里的字符串调 ``.get()`` 直接抛 AttributeError。
    因此合并交给 ``merge_history_commits()``，按缓存原序替换、不改位置。

    返回 dict：

    - ``window``：``[(raw, old|None, 是否抓)]``，与 raw_commits 同序、按 sha 去重
    - ``history``：``[已映射旧条目]``，仅含本轮拿到预算的；按新→旧
    - ``planned``：本轮真正要发的请求数 = window 内 need 数 + len(history)
    - ``total_need``：不限预算时需要补的总数（日志/验收用）
    - ``budget``：归一化后的预算

    预算归一化收在这里：``None`` 或 ``<=0`` 表示**不限**（按窗口+缓存总量封顶）。
    这条以前分散在 export() 与测试复刻体里，两边对「0 是不拉还是不限制」说法
    相反（旧用例断言 0=不拉），是个认知陷阱。
    """
    if budget is None or budget <= 0:
        budget = len(raw_commits) + len(prev_commits)

    window = []
    seen = set()
    planned = 0
    total_need = 0
    for c in raw_commits:
        sha = c.get("sha")
        if not sha or sha in seen:
            continue
        seen.add(sha)
        old = prev_commits.get(sha) if incremental else None
        if old is not None and not commit_needs_diff(old, skip_details):
            window.append((c, old, False))          # 命中缓存，0 次请求
            continue
        if skip_details:
            window.append((c, old, False))
            continue
        total_need += 1
        need = planned < budget
        if need:
            planned += 1
        window.append((c, old, need))

    history = []
    if incremental and not skip_details:
        api_shas = {c.get("sha") for c in raw_commits if c.get("sha")}
        missing = [
            old for sha, old in prev_commits.items()
            if sha and sha not in api_shas and commit_needs_diff(old, skip_details)
        ]
        # 按时间新→旧：预算不够时优先补最近的提交
        missing.sort(
            key=lambda x: x.get("author_date") or x.get("committer_date") or "",
            reverse=True,
        )
        total_need += len(missing)
        for old in missing:
            if planned >= budget:
                break
            history.append(old)
            planned += 1

    return {"window": window, "history": history, "planned": planned,
            "total_need": total_need, "budget": budget}


def build_backfilled_entry(old: dict, payload: dict) -> dict:
    """用本轮回补到的 ``/commits/{sha}`` 结果，给一条历史条目补上 diff。

    必须**新建**对象（与「命中缓存原样返回旧对象」相反）：旧条目没有 files 键，
    如果在原对象上打补丁，`prev_commits` 与 `commits` 会指向同一个 dict，
    下一轮的判据读到它自己的写入结果，成功/失败会互相污染
    （`prev_commits` 直接来自读盘对象，不做深拷贝）。
    """
    item = dict(old)
    item["files"] = [map_file(f) for f in (payload.get("files") or [])]
    # 与 build_commit_entry 的 fetched 分支保持一致：stats 键总是有值（缺省 {}）
    item["stats"] = payload.get("stats") or old.get("stats") or {}
    item["has_diff"] = True
    return item


def merge_history_commits(prev_commits: dict, api_shas: set,
                          hist_entries: list, fetch_results: dict) -> list:
    """把窗口外的历史 commit 按**缓存原序**并入 commits；回补成功的替换成新条目。

    返回 ``[(entry, 本轮回补成功?)]``。

    为什么不是「把历史条目塞进 window」：

      1. ``commits`` 的顺序必须与改前一致（与上一轮逐字节比对是验收手段）。
         历史块一直是缓存插入序，而回补按 ``author_date`` 新→旧挑预算；两个顺序
         混在一个列表里，一旦重排就把历史块顺序改了。
      2. window 元素是原始 API 形状，历史条目是已映射形状（见
         ``plan_commit_diffs`` 的说明），硬塞进 ``build_commit_entry`` 会在
         ``map_commit`` 的 parents 上抛 AttributeError。
      3. 本函数输出顺序 = prev_commits 插入顺序，与旧 step2 完全一致；只有
         「回补成功」的条目换对象、不换位置 → 顺序天然不变。
    """
    out = []
    targets = {old.get("sha") for old in hist_entries}
    for sha, old in prev_commits.items():
        if not sha or sha in api_shas:
            continue
        payload = fetch_results.get(sha) if sha in targets else None
        if payload is None:
            out.append((old, False))       # 没预算 / 抓取失败 → 原样保留，下轮重试
        else:
            out.append((build_backfilled_entry(old, payload), True))
    return out


def export(args) -> Path:
    # 每轮导出都必须重置进度状态：GUI 在同一进程内连续导出多个组合时，
    # 上一轮遗留的 overall=100 会让新一轮首帧直接显示 100%（见 reset_progress）。
    # set_stage_table 内部已含 reset_progress：同一进程里可能刚跑完全量检查，
    # 那时生效的是 CHECK_STAGES，必须切回导出的 17 个阶段，否则 check_cancel 之外
    # 的所有 progress() 都会找不到阶段、进度条纹丝不动。
    set_stage_table("export")
    # 同理，上一轮遗留的中断请求必须清掉：否则「中断 → 再点开始导出」会在入口立刻退出。
    # 放在这里而不是放在界面：避开「线程已启动、用户已点中断」那一瞬的丢失。
    reset_cancel()

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if args.token:
        token = args.token
    if not token:
        log("错误: 未设置 GITHUB_TOKEN")
        log("  PowerShell: $env:GITHUB_TOKEN = \"ghp_xxx\"")
        log("  CMD:        set GITHUB_TOKEN=ghp_xxx")
        sys.exit(1)

    repo = args.repo.strip("/")
    if not repo or "/" not in repo:
        log("错误: 请指定仓库，格式 owner/name（例如 --repo myorg/myrepo）")
        sys.exit(1)
    out = Path(args.out)
    incremental = bool(getattr(args, "incremental", True))

    # --hub-root 的合法性必须**在任何网络请求之前**校验：
    # 参数写错却先跑完半小时的拉取再报错，用户会白等一轮。
    hub_root_arg = getattr(args, "hub_root", None)
    hub_rel = None
    if hub_root_arg:
        try:
            hub_rel = out.resolve().relative_to(Path(hub_root_arg).resolve()).as_posix()
        except ValueError:
            log(f"错误: --hub-root 必须是输出目录的上级目录")
            log(f"  输出目录: {out.resolve()}")
            log(f"  --hub-root: {Path(hub_root_arg).resolve()}")
            log("  总览页只能通过相对路径引用项目包，两者必须在同一棵目录树里。")
            sys.exit(1)
        if hub_rel in ("", "."):
            log("错误: --hub-root 不能与输出目录相同（总览页要放在项目包的上级目录）")
            sys.exit(1)

    if out.exists() and any(out.iterdir()) and not args.force and not incremental:
        log(f"错误: 输出目录已存在且非空: {out}（可加 --force 覆盖，或开启增量导出）")
        sys.exit(1)

    prev = {}
    prev_asset_index = {}
    if incremental and out.exists() and (out / "data").is_dir():
        prev = load_previous_export(out)
        prev_asset_index = load_asset_index(out)
        n_commits = len(prev.get("commits") or [])
        n_prs = len(prev.get("prs") or [])
        n_diff = sum(1 for c in (prev.get("commits") or []) if c.get("has_diff") or (c.get("files")))
        log(f"增量模式: 缓存命中 commits={n_commits} (含diff {n_diff}), prs={n_prs}")
        if n_commits == 0 and n_prs == 0:
            log("  [warn] 未解析到缓存 data，将按全量导出（请确认输出目录正确）")
    elif incremental and out.exists() and any(out.iterdir()) and not (out / "data").is_dir():
        log("输出目录非空但无 data 缓存，将完整导出")
    else:
        log("全量导出（未启用增量或目录为空）")

    out.mkdir(parents=True, exist_ok=True)
    (out / "data").mkdir(exist_ok=True)
    copy_viewer(app_root() / "viewer", out)

    log(f"导出仓库: {repo}")
    log(f"输出目录: {out.resolve()}")

    # --- repo meta ---
    stage_begin("仓库信息")
    repo_info, _ = http_get(f"{API}/repos/{repo}", token)
    default_branch = repo_info.get("default_branch") or "main"
    meta = {
        "repo": repo,
        "full_name": repo_info.get("full_name"),
        "html_url": repo_info.get("html_url"),
        "description": repo_info.get("description"),
        "private": repo_info.get("private"),
        "default_branch": default_branch,
        "stargazers_count": repo_info.get("stargazers_count"),
        "forks_count": repo_info.get("forks_count"),
        "open_issues_count": repo_info.get("open_issues_count"),
        "language": repo_info.get("language"),
        "topics": repo_info.get("topics") or [],
        "created_at": repo_info.get("created_at"),
        "updated_at": repo_info.get("updated_at"),
        "pushed_at": repo_info.get("pushed_at"),
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "exporter": "Mirror_export",
        "incremental": incremental and bool(prev),
        "image_map": {},
        # limits / options 是**给全量检查（fullcheck）用的自述信息**，见
        # build_meta_self_description 的说明。
        **build_meta_self_description(args, incremental),
    }

    # --- tags & releases ---
    stage_begin("Tags/Releases", 2)
    log("拉取 tags ...")
    raw_tags = paginate(f"{API}/repos/{repo}/tags", token, args.max_tags, "tags")
    tags = [
        {
            "name": t.get("name"),
            "sha": (t.get("commit") or {}).get("sha"),
            "zipball_url": t.get("zipball_url"),
        }
        for t in raw_tags
    ]
    log(f"  tags: {len(tags)}")
    progress("Tags/Releases", 1, 2, f"tags {len(tags)}")

    log("拉取 releases ...")
    raw_releases = paginate(f"{API}/repos/{repo}/releases", token, args.max_tags, "releases")
    releases = [
        {
            "tag_name": r.get("tag_name"),
            "name": r.get("name"),
            "draft": r.get("draft"),
            "prerelease": r.get("prerelease"),
            "created_at": r.get("created_at"),
            "published_at": r.get("published_at"),
            "body": r.get("body") or "",
            "html_url": r.get("html_url"),
            "author": slim_user(r.get("author")),
            "target_commitish": r.get("target_commitish"),
        }
        for r in raw_releases
    ]
    log(f"  releases: {len(releases)}")
    progress("Tags/Releases", 2, 2, f"releases {len(releases)}")

    # --- release compare: commits / files / 关联 PR（增量：已有则复用） ---
    stage_begin("Release 对比", len(releases))
    log("为每个 Release 拉取对比 ...")
    prev_releases = {
        r.get("tag_name"): r for r in (prev.get("releases") or []) if r.get("tag_name")
    }
    # tags 新→旧；每个 release 对「它在 tags 里的前一个 tag」做 compare。
    # 注意：不能用 release 的下标去索引 tags —— 存在没有 Release 的 tag（CI/nightly 很常见），
    # 或 releases 条数/顺序与 tags 不一致时，下标会错位，导致 base 指向错误的 tag，
    # 甚至 base == head 自比（total_commits=0、无文件差异）。这里改为按 tag_name 定位。
    tag_names = [t.get("name") for t in tags if t.get("name")]
    tag_pos = {name: idx for idx, name in enumerate(tag_names)}
    # tag 名 → 它当前指向的 commit sha。用于判断「tag 被移动过没有」：
    # 强制推送会把 tag 指到别的提交，此时 published_at 一个字都不变，
    # 旧判据会一直复用那份早已过期的 compare（版本对比永远显示旧差异）。
    tag_sha = {t.get("name"): t.get("sha") for t in tags if t.get("name")}
    for i, rel in enumerate(releases):
        check_cancel()
        tag = rel.get("tag_name")
        old = prev_releases.get(tag)
        cur_head_sha = tag_sha.get(tag)
        # 从 body 里抽 #123 关联 PR。这一步只依赖 body（每轮都会重新拉到），
        # 与 compare 的缓存命中无关，因此必须放在复用判断之前无条件执行：
        # 否则命中缓存时 related_pr_nums 缺失，回填段会把 related_prs 覆盖成 []。
        body = rel.get("body") or ""
        rel["related_pr_nums"] = sorted({int(x) for x in re.findall(r"#(\d+)", body)})
        if release_compare_reuse_ok(old, rel, cur_head_sha, incremental):
            rel["compare"] = old["compare"]
            progress("Release 对比", i + 1, len(releases), f"{tag}（缓存）")
            continue
        # base = 该 release 对应 tag 在 tags 列表里的下一个（更旧的）tag；
        # 找不到该 tag 时退回「按 release 顺序取下一个」，保证旧行为不至于完全失效。
        pos = tag_pos.get(tag)
        if pos is not None:
            base = tag_names[pos + 1] if pos + 1 < len(tag_names) else None
        else:
            base = tag_names[i + 1] if i + 1 < len(tag_names) else None
        if base == tag:
            base = None   # 防御：绝不与自身对比
        compare = {"base": base, "head": tag, "head_sha": cur_head_sha,
                   "commits": [], "files": [], "total_commits": 0, "truncated": False}
        if base and not args.skip_details:
            try:
                cmp_url = f"{API}/repos/{repo}/compare/{urllib.parse.quote(base)}...{urllib.parse.quote(tag)}"
                raw_cmp, _ = http_get(cmp_url, token)
                c_commits = raw_cmp.get("commits") or []
                compare["total_commits"] = raw_cmp.get("total_commits") or len(c_commits)
                # 只保留列表展示需要的字段。
                # 必须带 parents：查看器 reachableSet() 沿 parents 回溯，
                # 缺该字段会让可达集合在此断链（版本对比的落后/分叉点失真、
                # Commit 页切到该 tag 也看不到更早历史）。与分支 compare 口径一致。
                compare["commits"] = [
                    {
                        "sha": c.get("sha"),
                        "message": (c.get("commit") or {}).get("message") or "",
                        "author_name": ((c.get("commit") or {}).get("author") or {}).get("name"),
                        "author_date": ((c.get("commit") or {}).get("author") or {}).get("date"),
                        "author": slim_user(c.get("author")),
                        "parents": [p.get("sha") for p in (c.get("parents") or []) if p.get("sha")],
                    }
                    for c in c_commits[:RELEASE_COMPARE_MAX_COMMITS]
                ]
                # 裁剪了就必须说：否则用户看到 100 条提交，以为这个版本就这么多，
                # 而 total_commits 明明写着 400，两处数字打架又都不解释。
                compare["truncated"] = len(c_commits) > RELEASE_COMPARE_MAX_COMMITS
                raw_files = raw_cmp.get("files") or []
                compare["files"] = [map_file(f) for f in raw_files[:RELEASE_COMPARE_MAX_FILES]]
                compare["files_truncated"] = len(raw_files) > RELEASE_COMPARE_MAX_FILES
                compare["ahead_by"] = raw_cmp.get("ahead_by")
                compare["behind_by"] = raw_cmp.get("behind_by")
                compare["status"] = raw_cmp.get("status")
            except Exception as e:
                log(f"  [warn] compare {base}...{tag} 失败: {e}")
                compare["error"] = str(e)
        rel["compare"] = compare
        log(f"  release {tag}: base={base}, commits={compare.get('total_commits', 0)}")
        progress("Release 对比", i + 1, len(releases), f"{tag}")

    log(f"  releases 对比完成")

    # --- commits：无限累积缓存；每轮从 HEAD 往回爬 max_commits，与本地合并，不丢历史 ---
    stage_begin("Commits")
    log(f"拉取 commits ({default_branch}) 本轮窗口 {args.max_commits} ...")
    raw_commits = paginate(
        f"{API}/repos/{repo}/commits?sha={urllib.parse.quote(default_branch)}",
        token,
        args.max_commits,
        "commits",
    )
    prev_commits = {c.get("sha"): c for c in (prev.get("commits") or []) if c.get("sha")}
    api_shas = {c.get("sha") for c in raw_commits if c.get("sha")}

    n_c_reuse = 0
    n_c_fetch = 0
    n_c_nodiff = 0
    commits = []

    # 本轮待补 diff：窗口 + 历史缓存共用同一个预算（唯一实现在 plan_commit_diffs）。
    # 串行分拣只做一次，后面的并行抓取与串行组装都只读这里的结论。
    plan = plan_commit_diffs(raw_commits, prev_commits, args.max_commit_diffs,
                             skip_details=args.skip_details,
                             incremental=incremental)
    window = plan["window"]
    hist_entries = plan["history"]
    n_window_need = sum(1 for _c, _o, need in window if need)
    n_hist_need = plan["total_need"] - n_window_need
    log(
        f"  缓存已有 {len(prev_commits)} 条 · 本轮 API 窗口 {len(raw_commits)} · "
        f"本轮计划 {plan['planned']}（窗口 {n_window_need} + 历史 {len(hist_entries)}）"
        f"（总待补 {plan['total_need']}，上限 {plan['budget']}）"
    )
    if n_hist_need:
        log(f"  窗口外历史待补 {n_hist_need} 条 · 本轮回补 {len(hist_entries)} 条"
            f"（需要限额请传 --max-commit-diffs）")

    # 1) 处理本轮 API 窗口（新→旧）
    #
    # 并发改造分三步，顺序不能颠倒（每步都有对应测试）：
    #   a. **串行**去重 + 定预算：在 plan_commit_diffs 里一次算完，并发里自增会超发
    #   b. **并行**抓 diff：只有拿到预算的那些才发请求（窗口 + 历史回补）
    #   c. **串行**按原顺序组装：`commits` 的顺序必须与改前一致
    # 分母仍是「API 窗口条数」：历史合并只是内存操作、不发请求，不该计入进度。
    stage_begin("Commit diff", len(raw_commits))
    t_commit = make_throttle(1)
    # 去重 + 定预算已在 plan_commit_diffs 里完成，这里只消费结论（保持原顺序）。
    n_c_nodiff = sum(1 for _c, _o, need in window if not need)

    # b. 并行抓 diff（窗口内 need=True 的 + 需要回补的历史条目）
    # 历史条目是已映射形状，但 _fetch_commit_diff 只读 c.get("sha")，可直接复用。
    fetch_targets = [c for c, _o, need in window if need] + list(hist_entries)
    fetch_results: dict = {}
    if fetch_targets:
        def _fetch_commit_diff(c):
            sha = c.get("sha")
            raw, _ = http_get(f"{API}/repos/{repo}/commits/{sha}", token)
            return sha, raw

        def _on_fetched(_idx, c, result):
            if result is not None:
                fetch_results[result[0]] = result[1]
            else:
                log(f"  [warn] commit {short_sha(c.get('sha'))} files 失败（已跳过）")

        parallel_map(
            _fetch_commit_diff,
            fetch_targets,
            what="commit diff",
            on_done=_on_fetched,
        )
    n_c_fetch = len(fetch_results)

    # c. 串行组装，顺序与改前一致
    n_commit_iter = 0
    n_commit_seen = 0
    for c, old, need in window:
        n_commit_iter += 1
        sha = c.get("sha")
        # 上报点在任何 continue 之前；分子用「已处理条数」而不是「成功条数」，
        # 否则失败/命中缓存的条目会让进度永远到不了 100%。
        if t_commit("Commit diff", n_commit_iter, len(window)):
            msg0 = ((c.get("commit") or {}).get("message") or "").split("\n")[0]
            progress("Commit diff", n_commit_iter, len(window),
                     f"{short_sha(sha)} {msg0[:48]}")
        commits.append(build_commit_entry(
            c, old, fetch_results.get(sha) if need else None, need,
            skip_details=args.skip_details))
        n_commit_seen += 1
    n_c_reuse = sum(1 for _c, o, need in window
                    if not need and o is not None
                    and not commit_needs_diff(o, args.skip_details))
    # 极端情况：窗口为空但本轮确实执行了该阶段，补一条 100% 让进度条到位
    if not window:
        progress("Commit diff", 0, 0, "无新 commit")

    # 2) 合并历史缓存：不在本轮窗口里的一律保留（无限累积）；本轮回补成功的换新条目
    n_h_backfill = 0
    if incremental and prev_commits:
        merged = merge_history_commits(prev_commits, api_shas,
                                       hist_entries, fetch_results)
        for entry, backfilled in merged:
            commits.append(entry)
            n_h_backfill += 1 if backfilled else 0
        if merged:
            log(f"  保留历史 commit: +{len(merged)}（缓存无限累积）"
                f"，本轮回补 diff {n_h_backfill} 条")

    log(
        f"  commits 总计 {len(commits)}（本轮 diff 新拉 {n_c_fetch}, "
        f"历史回补 {n_h_backfill}, 缓存复用 {n_c_reuse}, 无 diff {n_c_nodiff}）"
    )

    # --- pull requests（增量：updated_at 未变则复用详情） ---
    stage_begin("Pull Requests")
    log("拉取 pull requests ...")
    # 按编号（创建顺序）从新到旧拉取，保证数量上限时优先保留高编号
    raw_prs = paginate(f"{API}/repos/{repo}/pulls?state=all&sort=created&direction=desc", token, args.max_prs, "prs")
    prev_prs = {p.get("number"): p for p in (prev.get("prs") or []) if p.get("number")}
    prs = []
    n_pr_reuse = 0
    n_pr_fetch = 0
    stage_begin("PR 详情", len(raw_prs))
    t_pr = make_throttle(1)
    for i, pr in enumerate(raw_prs, 1):
        check_cancel()
        num = pr.get("number")
        old = prev_prs.get(num)
        # 进度放在循环最前：命中缓存走 continue 的也会计入，纯增量全命中时进度条照常走完
        if t_pr("PR 详情", i, len(raw_prs)):
            progress("PR 详情", i, len(raw_prs), f"#{num} {str(pr.get('title') or '')[:40]}")
        # 复用判据见 comment_reuse_ok / pr_reuse_ok（唯一实现，单测直接覆盖）
        if pr_reuse_ok(old, pr, incremental, args.skip_details):
            # 复用也要回填：老包的四个统计量是 0（旧 map_pr 写死），
            # files[] / commits_list 其实都在，就地补齐即可，不必重拉一轮。
            prs.append(backfill_pr_stats(old))
            n_pr_reuse += 1
            continue
        files = []
        comments = []
        pr_commits = []
        files_fetched = False
        pr_comments_fetched = False
        pr_commits_fetched = False
        # 三处 paginate 的原始返回值：截断事实只能从 Paginated 标记读，
        # 统一交给 pr_truncation_flags() 推导（唯一实现，单测直接覆盖）
        raw_files = None
        raw_pc = None
        raw_c = None
        if not args.skip_details:
            try:
                raw_files = paginate(f"{API}/repos/{repo}/pulls/{num}/files", token, 300, f"pr#{num} files")
                files = [map_file(f) for f in raw_files]
                files_fetched = True
            except Exception as e:
                log(f"  [warn] PR#{num} files 失败: {e}")
            try:
                raw_pc = paginate(f"{API}/repos/{repo}/pulls/{num}/commits", token, 100, f"pr#{num} commits")
                # /pulls/{n}/commits 从不返回文件 diff，这里既没传 files 也没传
                # fetched → 结果不带 files 键、has_diff 为 False（未知），
                # 而不是以前那样伪造一个「抓到了 0 个文件」。
                pr_commits = [map_commit(c) for c in raw_pc]
                # 与 files / comments 同口径：抓到了（哪怕 0 条）就是「已确认」，
                # 不能用 `bool(pr_commits)` 代替——那会让「PR 只有 0 条提交」的
                # 条目每轮都重拉，且永远写不出「已抓」的标记。
                pr_commits_fetched = True
            except Exception as e:
                log(f"  [warn] PR#{num} commits 失败: {e}")
            # PR 对话评论**无条件抓一次**。
            #
            # 旧实现是 `if (pr.get("comments") or 0) > 0:`，但 `/pulls` 列表项
            # 根本没有 comments 字段（实测字段表里只有 comments_url /
            # review_comment_url），判断恒为假 → 走 else 分支写死
            # `comments_fetched = True`。结果是：**所有包的 PR 对话评论从未被抓过**，
            # 还被假标记伪装成「已确认」，全量检查也看不出来。
            #
            # 抓到空结果同样算「已确认」（comments_fetched = True），
            # 下轮起靠 pr_comments_fetched 复用，不会每轮重拉。
            try:
                raw_c = paginate(f"{API}/repos/{repo}/issues/{num}/comments", token, 200, f"pr#{num} comments")
                comments = [
                    {
                        "user": slim_user(c.get("user")),
                        "created_at": c.get("created_at"),
                        "body": c.get("body") or "",
                    }
                    for c in raw_c
                ]
                pr_comments_fetched = True
            except Exception as e:
                log(f"  [warn] PR#{num} comments 失败: {e}")
            n_pr_fetch += 1
        entry = map_pr(pr, files, comments)
        entry["merged"] = bool(pr.get("merged_at"))
        entry["commits_list"] = pr_commits
        # 成功标记：与 files 内容解耦，保证「抓到空结果」与「没抓到」可区分
        entry["files_fetched"] = files_fetched
        # PR 提交条数的成功标记：与 files_fetched / pr_comments_fetched 同口径，
        # 抓到了（含 0 条）就是 True。用 `bool(pr_commits)` 会把「0 条」当成
        # 「没抓过」，那条 PR 每轮重拉且永远写不出标记（与 pr_commits_done 打架）。
        entry["pr_commits_fetched"] = pr_commits_fetched
        # PR 评论**必须用独立键**，不能沿用 comments_fetched：
        # 旧实现那个恒假闸门给所有 PR 写过假的 comments_fetched=true，
        # 键名相同就永远命中复用、永远不重抓。换键后旧包等价于「从来没有标记」，
        # 本轮必然重抓一次，自愈。检查侧也只认这个新键（见 fullcheck.py）。
        entry["pr_comments_fetched"] = pr_comments_fetched
        entry.pop("comments_fetched", None)   # 顺手清掉旧键，避免两个键并存误导后人
        # 三处截断标记：唯一实现在 pr_truncation_flags()（判据只认 paginate
        # 的 Paginated.truncated，禁止按 len() >= 上限 重算，那会假阳性）。
        entry.update(pr_truncation_flags(
            files_fetched, raw_files, pr_comments_fetched, raw_c, raw_pc))
        # 列表接口没有 comments 字段，以实际抓取结果为准回写。
        # 只有「抓全了」才写：被截断时写 len() 反而会把真实条数改小。
        if pr_comments_fetched and not entry["comments_truncated"]:
            entry["comments"] = len(comments)
        # 截断与「条数已知」是两件事：被截断时条数写不进去（怕写小），
        # 但用户至少该知道「这个 PR 的对话被截断了」。查看器据此显示 200+。
        # 判据见 pr_truncation_flags()：只认 paginate 的 truncated，不按 len() 重算。
        # 统计量回填必须排在 commits_list 落定之后，否则拿不到提交条数
        entry = backfill_pr_stats(entry)
        prs.append(entry)
    prs.sort(key=lambda p: (p.get("number") or 0), reverse=True)
    log(f"  PRs: {len(prs)}（详情新拉 {n_pr_fetch}, 缓存复用 {n_pr_reuse}）")

    # 回填 release 关联 PR（body 里的 #num）
    pr_index = {p.get("number"): p for p in prs}
    for rel in releases:
        nums = sorted(rel.get("related_pr_nums") or [], reverse=True)
        rel["related_prs"] = [
            {
                "number": n,
                "title": (pr_index.get(n) or {}).get("title"),
                "state": (pr_index.get(n) or {}).get("state"),
                "merged": (pr_index.get(n) or {}).get("merged"),
            }
            for n in nums
            if n in pr_index
        ]

    # --- issues（增量） ---
    stage_begin("Issues")
    log("拉取 issues ...")
    # 数量上限语义：<=0 表示「不限」（与 --max-prs 一致）。
    # 注意不能用 `len(issues) >= args.max_issues` 直接判断——当 max_issues=0（CLI 默认）时
    # 该表达式恒为真，会在第一条 issue 之后就 break，使「0=全部」实际只导出 1 条。
    issue_limit = int(getattr(args, "max_issues", 0) or 0)

    def issue_limit_reached(n: int) -> bool:
        return issue_limit > 0 and n >= issue_limit

    # 按编号（创建顺序）从新到旧拉取；边翻页边过滤 pull_request，
    # 上限按「真正的 issue 数」计，避免 PR 占比高时取不够数（旧实现用 max_issues*2 启发式）。
    raw_issues_all = paginate_skipping(
        f"{API}/repos/{repo}/issues?state=all&sort=created&direction=desc",
        token,
        issue_limit,
        "issues",
        skip=lambda it: bool(it.get("pull_request")),
    )
    prev_issues = {i.get("number"): i for i in (prev.get("issues") or []) if i.get("number")}
    issues = []
    n_i_reuse = 0
    n_i_fetch = 0
    # 进度分母用「过滤后的条目数」：paginate_skipping 已剔除 PR，
    # 这里再滤一次只作防御（保持行为与旧版一致），不应让分母把 PR 算进去。
    # **必须用 rewrap_paginated 重建**：Paginated 是 list 子类，列表推导会把它
    # 降级成普通 list，而 meta["paginate_truncated"]["issues"] 靠
    # getattr(..., "truncated", False) 取值 —— 直接重绑会让该标记恒为 False
    # （「撞上 --max-issues 上限」永远报不出来，正是本 PR 要消灭的静默）。
    raw_issues_all = rewrap_paginated(
        [it for it in raw_issues_all if not it.get("pull_request")],
        raw_issues_all,
    )
    progress("Issues", 0, len(raw_issues_all), "开始")
    t_issue = make_throttle(1)
    for i, item in enumerate(raw_issues_all, 1):
        check_cancel()
        num = item.get("number")
        # 同样放在循环前部：命中缓存的 issue 也要计入进度
        if t_issue("Issues", i, len(raw_issues_all)):
            progress("Issues", i, len(raw_issues_all), f"#{num} {str(item.get('title') or '')[:40]}")
        old = prev_issues.get(num)
        # 复用判据见 comment_reuse_ok / issue_reuse_ok（唯一实现，单测直接覆盖）。
        #
        # 历史：这里曾有一条 `or not (item.get("comments") or 0)`（「上游说 0 条
        # 就不用抓」）。它看似合理，实际是个死循环：老包（comments_fetched 是
        # 后加的标记）里的无评论条目永远命中这条捷径 → 整条复用并 continue →
        # 既不发请求、也永远不补标记 → 全量检查每轮都判它「评论没抓到」。
        # 去掉之后，这类条目会重拉一次；抓到空结果同样写 comments_fetched=True
        # （见下方 else 分支），一轮即收敛，此后永久复用。
        #
        # 注意：PR 段**不能**照搬这个写法 —— 旧包里 PR 的 comments_fetched 是
        # 假 true（那个恒假闸门写出来的），没有标记可补，只能换新键，
        # 见 comment_reuse_ok 的 docstring 与 PR 详情段。
        if issue_reuse_ok(old, item, incremental, args.skip_details):
            issues.append(old)
            n_i_reuse += 1
            if issue_limit_reached(len(issues)):
                break
            continue
        comments = []
        comments_fetched = False
        raw_c = None
        if (item.get("comments") or 0) > 0:
            if not args.skip_details:
                try:
                    raw_c = paginate(f"{API}/repos/{repo}/issues/{num}/comments", token, 200, f"issue#{num} comments")
                    comments = [
                        {
                            "user": slim_user(c.get("user")),
                            "created_at": c.get("created_at"),
                            "body": c.get("body") or "",
                        }
                        for c in raw_c
                    ]
                    comments_fetched = True
                except Exception as e:
                    log(f"  [warn] Issue#{num} comments 失败: {e}")
                n_i_fetch += 1
            # --skip-details：本轮有意不抓，保持 False，以便去掉该选项后能补抓
        else:
            # 本来就没有评论，无需抓取，视为已确认
            comments_fetched = True
        entry_issue = map_issue(item, comments)
        entry_issue["comments_fetched"] = comments_fetched
        # Issue 侧两手都看：分页标记（Paginated.truncated，撞 200 上限）+ 上游
        # 给的评论总数（总数 > 本地抓到的条数也是被 200 上限截断）。PR 侧只看
        # 分页标记——/pulls/{n}/comments 的列表接口没有可靠的计数可比。
        entry_issue["comments_truncated"] = issue_comments_truncated(
            comments_fetched, raw_c, item.get("comments"), len(comments)
        )
        issues.append(entry_issue)
        # 继承缓存里的 closed_by_pr（避免每次重查 timeline）
        if incremental and old and "closed_by_pr" in old:
            issues[-1]["closed_by_pr"] = old["closed_by_pr"]
        if issue_limit_reached(len(issues)):
            break
    issues.sort(key=lambda x: (x.get("number") or 0), reverse=True)
    log(f"  issues: {len(issues)}（详情新拉 {n_i_fetch}, 缓存复用 {n_i_reuse}）")

    # --- 标记「由哪个 PR 关闭」：解析 PR body 的 Closes/Fixes #n，以及 timeline ---
    log("关联 Issue ↔ 关闭它的 PR ...")
    close_re = re.compile(
        r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)",
        re.I,
    )
    closed_by_map: dict[int, dict] = {}
    for p in prs:
        body = p.get("body") or ""
        for m in close_re.finditer(body):
            n = int(m.group(1))
            if n not in closed_by_map:
                closed_by_map[n] = {
                    "number": p.get("number"),
                    "title": p.get("title"),
                    "merged": p.get("merged"),
                    "state": p.get("state"),
                    "source": "pr_body",
                }
    # 只对「关闭且缓存里还没有 closed_by_pr」的 issue 查 timeline，避免每次导出重复打 30 次
    need_timeline = []
    for i in issues:
        if i.get("state") != "closed":
            continue
        n = i.get("number")
        if n in closed_by_map:
            continue
        # 缓存里已有 closed_by_pr 字段（含 null）则不重查
        if incremental and i.get("closed_by_pr") is not None:
            continue
        if incremental and "closed_by_pr" in i and i.get("closed_by_pr") is None:
            # 上次已查过且没有，不再查
            continue
        need_timeline.append(i)

    if not args.skip_details:
        need_timeline = need_timeline[:20]
        if need_timeline:
            log(f"  timeline 待查 {len(need_timeline)} 条（仅缺失项）")
        stage_begin("Issue 关联", len(need_timeline))
        for idx, iss in enumerate(need_timeline, 1):
            check_cancel()
            n = iss.get("number")
            try:
                events, _ = http_get(f"{API}/repos/{repo}/issues/{n}/timeline", token)
                if not isinstance(events, list):
                    # 不能 continue：那会跳过下面的 progress()，该轮 done 少记一次，
                    # 阶段永远到不了 total（GUI 停在 N-1/N）。这里只记 warn，
                    # 统一在循环末尾上报进度。
                    log(f"  [warn] issue#{n} timeline 返回非列表，已跳过")
                else:
                    for ev in events:
                        et = ev.get("event")
                        src = ev.get("source") or {}
                        src_issue = src.get("issue") or {}
                        if src_issue.get("pull_request") and et in (
                            "cross-referenced", "connected", "closed", "referenced"
                        ):
                            pr_num = src_issue.get("number")
                            pr = pr_index.get(pr_num) or {}
                            closed_by_map[n] = {
                                "number": pr_num,
                                "title": pr.get("title") or src_issue.get("title"),
                                "merged": pr.get("merged"),
                                "state": pr.get("state") or src_issue.get("state"),
                                "source": "timeline",
                            }
                            break
            except Exception as e:
                log(f"  [warn] issue#{n} timeline 失败: {e}")
            # 上报点必须在所有分支之后（不得被 continue 跳过）
            progress("Issue 关联", idx, len(need_timeline), f"issue#{n}")

    for iss in issues:
        n = iss.get("number")
        if n in closed_by_map:
            iss["closed_by_pr"] = closed_by_map[n]
        elif "closed_by_pr" not in iss:
            iss["closed_by_pr"] = None
    log(f"  closed_by 命中 {sum(1 for i in issues if i.get('closed_by_pr'))} 条")

    # --- file tree + text contents（按 blob sha 增量） ---
    stage_begin("文件树")
    log(f"拉取文件树 ({default_branch}) ...")
    tree_url = f"{API}/repos/{repo}/git/trees/{urllib.parse.quote(default_branch)}?recursive=1"
    tree_resp, _ = http_get(tree_url, token)
    tree_items = tree_resp.get("tree") or []
    truncated = bool(tree_resp.get("truncated"))

    prev_files = prev.get("files") or {}
    prev_contents = prev_files.get("contents") or {}
    prev_tree_sha = {}
    for t in prev_files.get("tree") or []:
        if t.get("path") and t.get("sha"):
            prev_tree_sha[t["path"]] = t["sha"]

    # 先按增量规则把树过一遍，算出「需要新下载的文本数」作为进度分母，
    # 否则分母只能边跑边长，百分比会乱跳。
    tree_kept = [
        t for t in tree_items
        if not any(
            (t.get("path") or "").startswith(p) or f"/{p}" in f"/{t.get('path') or ''}"
            for p in SKIP_DIR_PREFIX
        )
    ]
    text_targets = []
    for t in tree_kept:
        if t.get("type") != "blob":
            continue
        path = t.get("path") or ""
        size = t.get("size") or 0
        if not (args.include_contents and is_textish(path) and size <= args.max_file_bytes):
            continue
        if incremental and path in prev_contents and prev_tree_sha.get(path) == t.get("sha"):
            continue  # 命中缓存，不计入本阶段分母
        text_targets.append(t)
    progress("文件树", len(tree_kept), len(tree_kept), f"{len(text_targets)} 个文本待下载")

    files_meta = []
    contents = {}
    text_count = 0     # 本轮**新下载**的文本数（仅用于日志 / file_stats）
    text_done = 0      # 本轮**已处理**的文本数（成功 / 失败 / 复用都计入，作为进度分子）
    text_reuse = 0
    text_failed = 0    # 抓取失败的文本数（与「主动跳过」分开记）
    skipped = 0
    # --- 文件内容（并行） ---
    #
    # 与 Commit diff 段同样的三步式改造：先串行判定「谁要下载、谁命中缓存」，
    # 再并行下载，最后串行落进 `contents`。这样做的原因是：
    #   1. 判定要读 `prev_contents` / `prev_tree_sha`，并发读没问题，
    #      但把判定与下载混在一起会让分母（text_targets）无法提前确定；
    #   2. 落盘/写 dict 必须单线程，否则 `contents` 的写入顺序不确定。
    stage_begin("文件内容", len(text_targets))
    t_text = make_throttle(1)
    for t in tree_kept:
        check_cancel()
        path = t.get("path") or ""
        typ = t.get("type")
        if typ == "tree":
            files_meta.append({"path": path, "type": "tree", "size": 0})
            continue
        if typ != "blob":
            continue
        size = t.get("size") or 0
        files_meta.append({
            "path": path,
            "type": "blob",
            "size": size,
            "sha": t.get("sha"),
            "url": t.get("url"),
        })

    # 1) 串行分拣：命中缓存的直接进 contents，其余进待下载列表
    download_targets = []
    for t in tree_kept:
        path = t.get("path") or ""
        if t.get("type") != "blob":
            continue
        size = t.get("size") or 0
        if not (args.include_contents and is_textish(path) and size <= args.max_file_bytes):
            continue
        if (
            incremental
            and path in prev_contents
            and prev_tree_sha.get(path) == t.get("sha")
        ):
            contents[path] = prev_contents[path]
            text_reuse += 1
            continue
        download_targets.append(t)
    # 缓存命中的也算「已处理」，否则纯增量导出时该阶段纹丝不动
    text_done = text_reuse
    if text_reuse and t_text("文件内容", text_done, len(text_targets)):
        progress("文件内容", text_done, len(text_targets), f"复用 {text_reuse} 个")

    # 2) 并行下载（只拿数据，不写任何共享结构）
    if download_targets:
        def _fetch_text(t):
            raw, _ = http_get(t["url"], token, accept="application/vnd.github.raw")
            return raw

        fetched_text: dict = {}

        def _on_text(_idx, t, raw):
            path = t.get("path") or ""
            nonlocal text_done, text_count, text_failed
            if raw is not None:
                text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
                fetched_text[path] = text
                text_count += 1
            else:
                # 「抓失败」与「主动跳过」是两件事：前者是缺陷、后者是用户的
                # 选择。旧实现把两者记进同一个 skipped，导出报告里看不出
                # 「有 12 个文件没下下来」和「用户没开 --include-contents」的
                # 区别，失败被静默吞掉。
                text_failed += 1
            # 失败也计入进度分子：否则该阶段（权重最高）会零上报、进度条停住
            text_done += 1
            if t_text("文件内容", text_done, len(text_targets)):
                progress("文件内容", text_done, len(text_targets),
                         path if raw is not None else f"{path}（失败）")

        parallel_map(_fetch_text, download_targets, what="文件内容",
                     on_done=_on_text)
        contents.update(fetched_text)

    # 3) 统计被跳过的（二进制 / 超上限 / 未开 --include-contents）
    for t in tree_kept:
        path = t.get("path") or ""
        if t.get("type") != "blob":
            continue
        size = t.get("size") or 0
        if not (args.include_contents and is_textish(path) and size <= args.max_file_bytes):
            skipped += 1

    files_meta.sort(key=lambda x: x["path"])
    log(f"  文件树: {len(files_meta)} 项, 新下文本 {text_count}, 缓存复用 {text_reuse}, "
        f"跳过 {skipped}, 失败 {text_failed}, truncated={truncated}")

    meta["file_stats"] = {
        "total": len(files_meta),
        "contents": text_count,
        "contents_reused": text_reuse,
        # skipped 保留为「失败 + 主动跳过」的和，老消费方语义不变；
        # 新增两项把两者分开，报告里能区分「没开选项」与「下载失败」。
        "skipped": skipped + text_failed,
        "contents_skipped": skipped,
        "contents_failed": text_failed,
        "tree_truncated": truncated,
        # branches 段稍后填充；先给默认值，保证 --no-branches 时字段仍存在
        "branches": 0,
        "branches_api": 0,
        "branches_reused": 0,
        "branches_stale": False,
    }
    # 五个顶层列表的「是否撞上 --max-* 上限」标记。
    # 以前 paginate 切片后什么也不说，用户拿到 80 个 PR 完全看不出
    # 上游其实有 400 个。这里只登记事实，不参与任何判定（检查侧另行处理）。
    meta["paginate_truncated"] = {
        "prs": bool(getattr(raw_prs, "truncated", False)),
        "issues": bool(getattr(raw_issues_all, "truncated", False)),
        "tags": bool(getattr(raw_tags, "truncated", False)),
        "releases": bool(getattr(raw_releases, "truncated", False)),
        "commits": bool(getattr(raw_commits, "truncated", False)),
    }
    if any(meta["paginate_truncated"].values()):
        _t = [k for k, v in meta["paginate_truncated"].items() if v]
        log(f"  [warn] 以下列表已达 --max-* 上限，可能还有更多: {', '.join(_t)}")
    # 与截断标记并列，但成因完全不同：capped 表示「翻到了 10000 条保护上限」，
    # 与 --max-* 无关（无限模式下也会发生）。以前它只打一行 [warn]，meta 里
    # 查不到，事后无法判断「这个包到底是不是被 10000 条截断过」。
    meta["paginate_capped"] = {
        "prs": bool(getattr(raw_prs, "capped", False)),
        "issues": bool(getattr(raw_issues_all, "capped", False)),
        "tags": bool(getattr(raw_tags, "capped", False)),
        "releases": bool(getattr(raw_releases, "capped", False)),
        "commits": bool(getattr(raw_commits, "capped", False)),
    }
    if any(meta["paginate_capped"].values()):
        _c = [k for k, v in meta["paginate_capped"].items() if v]
        log(f"  [warn] 以下列表已达 10000 条保护上限，数据被硬截断: {', '.join(_c)}")

    # --- download images (增量按 blob sha) + 正文外链图片 ---
    tree_image_paths = [
        t.get("path") or ""
        for t in tree_items
        if (t.get("type") == "blob")
        and Path(t.get("path") or "").suffix.lower() in IMAGE_EXT
        and not any((t.get("path") or "").startswith(p) for p in SKIP_DIR_PREFIX)
    ]
    if not args.no_assets:
        log("下载图片资源 ...")
        img_new, img_skip = download_repo_images(
            repo, token, tree_items, out,
            prev_index=prev_asset_index if incremental else None,
            stage="仓库图片",
        )
        meta["file_stats"]["images"] = img_new
        meta["file_stats"]["images_reused"] = img_skip
        # PR/Issue/Release 正文中的外链图片（user-attachments 等）
        body_urls = collect_body_image_urls(prs, issues, releases)
        if body_urls:
            log(f"下载正文图片 ({len(body_urls)} 个 URL) ...")
            stage_begin("正文图片")
            # 私有库 user-attachments 直链 404：先 GraphQL bodyHTML 解析成可下载 CDN URL
            aliases = resolve_attachment_aliases(repo, prs, issues, releases, token)
            image_map, b_new, b_skip, b_fail = download_body_images(
                body_urls,
                token,
                out,
                repo,
                tree_image_paths,
                reuse=incremental,
                aliases=aliases,
                stage="正文图片",
            )
            # 与上一轮合并：本轮没扫到的 URL（数量上限调小 / 条目被删）仍保留旧映射，
            # 只要 assets 里的文件还在，内网就还能显示
            meta["image_map"] = merge_image_map(
                (prev.get("meta") or {}).get("image_map") if incremental else None,
                image_map,
                out,
            )
            meta["file_stats"]["body_images"] = b_new
            meta["file_stats"]["body_images_reused"] = b_skip
            meta["file_stats"]["body_images_failed"] = b_fail
        else:
            meta["file_stats"]["body_images"] = 0
            meta["file_stats"]["body_images_reused"] = 0
            meta["file_stats"]["body_images_failed"] = 0
            # 本轮没有正文图片 URL：沿用上一轮映射（文件仍在 assets/externals）
            meta["image_map"] = merge_image_map(
                (prev.get("meta") or {}).get("image_map") if incremental else None,
                None,
                out,
            )
    else:
        meta["file_stats"]["images"] = 0
        meta["file_stats"]["images_reused"] = 0
        meta["file_stats"]["body_images"] = 0
        meta["file_stats"]["body_images_reused"] = 0
        meta["file_stats"]["body_images_failed"] = 0
        # --no-assets：不下载新图片，但不得清掉上一轮已下载文件的映射
        meta["image_map"] = merge_image_map(
            (prev.get("meta") or {}).get("image_map") if incremental else None,
            None,
            out,
        )

    # 资产索引写盘失败次数（0 = 正常）。非 0 表示下一轮会把已下的图重下一遍，
    # 代价是几百次请求；日志里只有一行 [warn]，不落到 meta 就查不到。
    meta["file_stats"]["index_save_failed"] = _INDEX_SAVE_FAILED["n"]

    # --- branches（清单 + 头部提交摘要 + 与默认分支的对比） ---
    # 只读镜像语义：分支列表是「快照」，上游删掉的分支本包不再保留（与 commit 的无限累积相反）。
    # 为省配额：tip 已落在主干历史里的分支（纯落后）不发请求，直接 0 次 API 得到结果。
    branches = []
    if getattr(args, "no_branches", False):
        stage_begin("Branches")
        log("跳过 branches（--no-branches）")
    else:
        stage_begin("Branches")
        log("拉取 branches ...")
        prev_branches = {
            b.get("name"): b for b in (prev.get("branches") or []) if b.get("name")
        }
        branches_failed = False
        try:
            raw_branches = paginate(
                f"{API}/repos/{repo}/branches",
                token,
                getattr(args, "max_branches", 100),
                "branches",
            )
        except Exception as e:
            # 请求失败与「上游真的没有分支」必须区分：分支是快照语义，
            # 若把失败当成空结果写出，上一轮抓到的分支会被静默清空、缓存也被连带摧毁。
            # 这里回退到上一轮快照（宁可保留旧数据），并明确标注本轮未刷新。
            branches_failed = True
            log(f"  [warn] branches 失败: {e}")
            if prev_branches:
                raw_branches = [
                    {
                        "name": b.get("name"),
                        "commit": {"sha": b.get("sha")},
                        "protected": b.get("protected"),
                    }
                    for b in prev_branches.values()
                ]
                log(f"  [warn] 沿用上一轮分支快照 {len(raw_branches)} 条（本轮未刷新）")
            else:
                raw_branches = []
                log("  [warn] 无上一轮分支快照可沿用，本次 branches 为空")
        # 主干 tip：优先取本轮 API 窗口第一条（最新），否则用默认分支的分支条目
        main_tip = None
        for c in raw_commits:
            if c.get("sha"):
                main_tip = c.get("sha")
                break
        if not main_tip:
            for b in raw_branches:
                if b.get("name") == default_branch:
                    main_tip = (b.get("commit") or {}).get("sha")
                    break
        # sha -> commit 摘要（主干历史，用于零请求补头部信息）
        commit_by_sha = {}
        for c in commits:
            if c.get("sha"):
                commit_by_sha[c["sha"]] = c
        for sha, c in prev_commits.items():
            commit_by_sha.setdefault(sha, c)
        # sha -> parents（本地兜底用）
        parents_map = {}
        for c in commits:
            if c.get("sha"):
                parents_map[c["sha"]] = [p for p in (c.get("parents") or []) if p]
        for sha, c in prev_commits.items():
            parents_map.setdefault(sha, [p for p in (c.get("parents") or []) if p])
        # 主干 tip 的祖先集合（判断分支 tip 是否已包含于主干），以及已知历史是否完整
        def ancestors_of(start):
            seen = set()
            if not start:
                return seen
            stack = [start]
            while stack:
                cur = stack.pop()
                if cur in seen:
                    continue
                seen.add(cur)
                stack.extend(parents_map.get(cur, []))
            return seen

        main_ancestors = ancestors_of(main_tip)
        # 已知图闭合（每个已知 commit 的 parents 都在图内）才说明走到了根，
        # 否则本地算出的「落后条数」只是下界，需在数据里标明 approx。
        history_complete = not any(
            p not in parents_map
            for ps in parents_map.values()
            for p in ps
        )

        stage_begin("分支对比", len(raw_branches))
        t_branch = make_throttle(1)
        n_branch_reuse = 0
        n_branch_api = 0
        n_branch_contained = 0
        max_branch_commits = int(getattr(args, "max_branch_commits", 100) or 0)

        for i, rb in enumerate(raw_branches, 1):
            check_cancel()
            name = rb.get("name")
            sha = (rb.get("commit") or {}).get("sha")
            if not name:
                continue
            entry = {
                "name": name,
                "sha": sha,
                "protected": bool(rb.get("protected")),
                "default": name == default_branch,
                # 增量判据：compare 的 ahead/behind 依赖默认分支，改名后必须重拉。
                # 必须在此处就写好，否则 reuse / contained 两条 continue 路径会漏掉它。
                "default_branch": default_branch,
            }

            # 增量：sha / 默认分支名 / **主干 tip** 都未变且上轮已有 compare/head → 整条复用
            # 必须比对主干 tip：ahead_by / behind_by 是相对主干算的，主干前进后旧值就错了。
            # 旧缓存没有 base_sha 字段时视为不匹配 —— 宁可重拉一次 compare，也不展示陈旧数字。
            old = prev_branches.get(name) if incremental else None
            old_cmp = (old or {}).get("compare") or {}
            if (
                old
                and old.get("sha") == sha
                and old.get("compare") is not None
                and old.get("head") is not None
                and old.get("default_branch") == default_branch
                and old_cmp.get("base") == default_branch
                and old_cmp.get("base_sha") == main_tip
            ):
                entry["head"] = old.get("head")
                entry["compare"] = old.get("compare")
                n_branch_reuse += 1
                branches.append(entry)
                if t_branch("分支对比", i, len(raw_branches)):
                    progress("分支对比", i, len(raw_branches), f"{name}（缓存）")
                continue

            # 头部提交摘要：能从本地 commit 池拿到就不发请求
            head = None
            local = commit_by_sha.get(sha)
            if local:
                head = {
                    "message": local.get("message") or "",
                    "author_name": local.get("author_name"),
                    "author_date": local.get("author_date"),
                }

            # 分支 tip 已包含于主干（纯落后）：0 次 API，本地算 ahead/behind
            if sha and sha in main_ancestors:
                n_branch_contained += 1
                entry["head"] = head or (old or {}).get("head")
                same_tip = bool(main_tip) and sha == main_tip
                if same_tip:
                    # 与主干同一提交：既没领先也没落后
                    ahead, behind, status = 0, 0, "identical"
                else:
                    # 落后 = 主干可达但该分支不可达的提交数（有完整历史时精确，否则为下界）
                    ahead = 0
                    behind = len(main_ancestors - ancestors_of(sha))
                    status = "behind"
                cmp_block = {
                    "base": default_branch,
                    "base_sha": main_tip,   # 供增量复用判据比对「主干 tip 是否变过」
                    "ahead_by": ahead,
                    "behind_by": behind,
                    "status": status,
                    "merge_base": sha,
                    "commits": [],
                    "files": [],
                    "truncated": False,
                }
                # 历史不完整时 behind 只是下界，明确标注，避免内网误读为精确值
                if not history_complete and not same_tip:
                    cmp_block["behind_approx"] = True
                entry["compare"] = cmp_block
                branches.append(entry)
                if t_branch("分支对比", i, len(raw_branches)):
                    progress("分支对比", i, len(raw_branches), f"{name}（已包含于主干）")
                continue

            # 需要一次 compare：{主干tip}...{分支tip}
            # --skip-details 仍拉 ahead/behind/commits 骨架，只跳过 files（决策 a）
            cmp_block = None
            if main_tip and sha and main_tip != sha:
                try:
                    cmp_url = (
                        f"{API}/repos/{repo}/compare/"
                        f"{urllib.parse.quote(main_tip)}...{urllib.parse.quote(sha)}"
                    )
                    raw_cmp, _ = http_get(cmp_url, token)
                    n_branch_api += 1
                    c_commits = raw_cmp.get("commits") or []
                    total = raw_cmp.get("total_commits")
                    if total is None:
                        total = len(c_commits)
                    keep = c_commits[:max_branch_commits] if max_branch_commits > 0 else c_commits
                    cmp_block = {
                        "base": default_branch,
                        "base_sha": main_tip,   # 供增量复用判据比对「主干 tip 是否变过」
                        "ahead_by": raw_cmp.get("ahead_by"),
                        "behind_by": raw_cmp.get("behind_by"),
                        "status": raw_cmp.get("status"),
                        "merge_base": (raw_cmp.get("merge_base_commit") or {}).get("sha"),
                        "total_commits": total,
                        # 只保留列表展示所需字段（与 release compare 同一裁剪口径）
                        "commits": [
                            {
                                "sha": c.get("sha"),
                                "message": (c.get("commit") or {}).get("message") or "",
                                "author_name": ((c.get("commit") or {}).get("author") or {}).get("name"),
                                "author_date": ((c.get("commit") or {}).get("author") or {}).get("date"),
                                "author": slim_user(c.get("author")),
                                "parents": [p.get("sha") for p in (c.get("parents") or [])],
                            }
                            for c in keep
                        ],
                        # 截断判定要同时覆盖两种来源：
                        #   ① compare 单次返回有上限（total > 实际返回条数）
                        #   ② 本次按 --max-branch-commits 主动裁剪（total > 保留条数）
                        # 只看 ① 会在「独有提交 100 < N <= compare 上限」时漏报，
                        # 用户看到被裁后的条数却没有任何「已截断」提示。
                        "truncated": bool(total and total > len(keep)),
                        # 保留「因 API 上限而截断」的原始语义，供需要区分两种截断的调用方使用
                        "api_truncated": bool(total and total > len(c_commits)),
                        "files": [] if args.skip_details else [map_file(f) for f in (raw_cmp.get("files") or [])],
                    }
                    if not head and cmp_block["commits"]:
                        tip_c = next(
                            (c for c in cmp_block["commits"] if c.get("sha") == sha),
                            cmp_block["commits"][-1],
                        )
                        head = {
                            "message": tip_c.get("message") or "",
                            "author_name": tip_c.get("author_name"),
                            "author_date": tip_c.get("author_date"),
                        }
                except Exception as e:
                    log(f"  [warn] compare {default_branch}...{name} 失败: {e}")
                    cmp_block = {"base": default_branch, "error": str(e)}
            else:
                # 无法对比（无主干 tip / 与主干同一提交）：保留旧块或写空骨架
                cmp_block = (old or {}).get("compare") or {
                    "base": default_branch, "base_sha": main_tip, "ahead_by": None, "behind_by": None,
                    "status": None, "merge_base": None, "commits": [], "files": [],
                    "truncated": False,
                }

            entry["head"] = head or (old or {}).get("head")
            entry["compare"] = cmp_block
            branches.append(entry)
            if t_branch("分支对比", i, len(raw_branches)):
                progress("分支对比", i, len(raw_branches), name)

        log(
            f"  branches: {len(branches)}（compare 新拉 {n_branch_api}, 缓存复用 {n_branch_reuse}, "
            f"已包含于主干 {n_branch_contained}）"
            + ("　[本轮 branches 请求失败，数据来自上一轮快照]" if branches_failed else "")
        )
        meta["file_stats"]["branches"] = len(branches)
        meta["file_stats"]["branches_api"] = n_branch_api
        meta["file_stats"]["branches_reused"] = n_branch_reuse
        # 供诊断：本轮分支快照是否因请求失败而沿用上一轮
        meta["file_stats"]["branches_stale"] = branches_failed

    # --- graph.js：提交池（非主干节点 + 引用表） ---
    # 供查看器按 ref 沿 parents 回溯（Commit 页切换分支）与渲染分支树。
    # 语义：graph 是「当前分支 / 标签状态」的视图模型，每轮按线上重新派生，**不做跨轮累积**——
    # 上游删掉分支后，其独有提交也随之从图中消失（与 branches 的快照语义一致）。
    # 主干历史的事实来源仍是 commits.js（无限累积），已合并的提交不会因此丢失。
    graph_nodes: dict = {}
    graph_branches: dict = {}
    graph_tags: dict = {}
    graph_truncated = False

    for b in branches:
        if b.get("name") and b.get("sha"):
            graph_branches[b["name"]] = b["sha"]
    for t in tags:
        if t.get("name") and t.get("sha"):
            graph_tags[t["name"]] = t["sha"]

    # 主干已导出的 sha：这些提交不进 graph（查看器运行时把两个池合并）
    main_pool = {c.get("sha") for c in commits if c.get("sha")}

    def _add_compare_node(c: dict) -> None:
        sha = c.get("sha")
        if not sha or sha in main_pool or sha in graph_nodes:
            return
        graph_nodes[sha] = {
            "sha": sha,
            "message": c.get("message") or "",
            "author_name": c.get("author_name"),
            "author_date": c.get("author_date"),
            "author": c.get("author") or {},
            "parents": [p for p in (c.get("parents") or []) if p],
        }

    for b in branches:
        cmp_block = b.get("compare") or {}
        if cmp_block.get("truncated"):
            graph_truncated = True
        for c in cmp_block.get("commits") or []:
            _add_compare_node(c)

    def _add_stub(sha: str) -> None:
        """父提交/引用指向镜像外的提交：建占位节点，图上画虚线而不是假装连得上。"""
        if not sha or sha in main_pool or sha in graph_nodes:
            return
        graph_nodes[sha] = {
            "sha": sha,
            "message": "",
            "author_name": None,
            "author_date": None,
            "author": {},
            "parents": [],
            "stub": True,
        }

    # release compare 里的真实提交记录：这些 sha 不能建 stub，
    # 否则查看器 commitPool 的 Map 去重会让空 stub 遮蔽真实记录（老 tag 的提交全不可见）。
    # 注意 release compare 的 commits 不进 graph_nodes，故必须单独收集。
    release_known: set = set()
    for r in releases:
        for c in (r.get("compare") or {}).get("commits") or []:
            sha_c = c.get("sha")
            if sha_c:
                release_known.add(sha_c)

    def _add_stub_safe(sha: str) -> None:
        """建占位，但绝不覆盖「已有真实记录」的 sha。"""
        if sha and sha in release_known:
            return
        _add_stub(sha)

    # 引用指向的提交：不在主干池也不在节点池 → 占位（如 compare 失败的领先分支）
    for sha in list(graph_branches.values()) + list(graph_tags.values()):
        _add_stub_safe(sha)
    # 节点引用的父提交：缺失则占位（导出窗口外 / compare 截断）
    for node in list(graph_nodes.values()):
        for p in node.get("parents") or []:
            _add_stub_safe(p)

    # --- 分支独有 commit 的逐条 diff（预算控制 + 增量复用） ---
    # 复用上一轮 graph 节点里已抓到的 diff（按 sha 命中，不消耗预算）。
    prev_graph_nodes = {}
    for n in (prev.get("graph") or {}).get("nodes") or []:
        if isinstance(n, dict) and n.get("sha"):
            prev_graph_nodes[n["sha"]] = n

    def _node_has_diff(n: dict) -> bool:
        return bool(n.get("has_diff")) or ("files" in n)

    branch_diff_budget = int(getattr(args, "max_branch_diffs", 30) or 0)
    if args.skip_details:
        branch_diff_budget = 0
    n_bd_fetch = 0
    n_bd_reuse = 0
    n_bd_nodiff = 0

    # 只为真实节点（非 stub）补 diff，按时间新→旧，保证预算优先给最近的提交
    diff_targets = [
        n for n in graph_nodes.values()
        if not n.get("stub") and n.get("sha")
    ]
    diff_targets.sort(
        key=lambda n: (n.get("author_date") or "", n.get("sha") or ""),
        reverse=True,
    )
    stage_begin("分支 diff", len(diff_targets))
    t_bdiff = make_throttle(1)
    for i, node in enumerate(diff_targets, 1):
        check_cancel()
        sha = node["sha"]
        old = prev_graph_nodes.get(sha)
        if old is not None and _node_has_diff(old):
            # 命中缓存：整块复用，且**不计入预算**
            node["files"] = old.get("files") or []
            node["stats"] = old.get("stats") or {}
            node["has_diff"] = True
            n_bd_reuse += 1
            if t_bdiff("分支 diff", i, len(diff_targets)):
                progress("分支 diff", i, len(diff_targets), f"{short_sha(sha)}（缓存）")
            continue
        if n_bd_fetch >= branch_diff_budget:
            n_bd_nodiff += 1
            if t_bdiff("分支 diff", i, len(diff_targets)):
                progress("分支 diff", i, len(diff_targets), f"{short_sha(sha)}（超出预算）")
            continue
        try:
            raw_c, _ = http_get(f"{API}/repos/{repo}/commits/{sha}", token)
            node["files"] = [map_file(f) for f in (raw_c.get("files") or [])]
            node["stats"] = raw_c.get("stats") or {}
            node["has_diff"] = True
            n_bd_fetch += 1
        except Exception as e:
            log(f"  [warn] 分支 commit {short_sha(sha)} diff 失败: {e}")
            n_bd_nodiff += 1
        if t_bdiff("分支 diff", i, len(diff_targets)):
            progress("分支 diff", i, len(diff_targets), short_sha(sha))
    if not diff_targets:
        progress("分支 diff", 0, 0, "无分支独有提交")

    graph = {
        "default_branch": default_branch,
        "refs": {"branches": graph_branches, "tags": graph_tags},
        "nodes": list(graph_nodes.values()),
        "truncated": graph_truncated,
    }
    meta["file_stats"]["graph_nodes"] = len(graph_nodes)
    meta["file_stats"]["graph_truncated"] = graph_truncated
    meta["file_stats"]["branch_diffs"] = n_bd_fetch
    meta["file_stats"]["branch_diffs_reused"] = n_bd_reuse
    meta["file_stats"]["branch_diffs_skipped"] = n_bd_nodiff
    if not getattr(args, "no_branches", False):
        log(
            f"  graph: 节点 {len(graph_nodes)}（主干池 {len(main_pool)} 不重复存）, "
            f"refs 分支 {len(graph_branches)} / 标签 {len(graph_tags)}, truncated={graph_truncated}"
        )
        if diff_targets:
            log(
                f"  分支 commit diff: 新拉 {n_bd_fetch}, 缓存复用 {n_bd_reuse}, "
                f"未拉 {n_bd_nodiff}（预算 {branch_diff_budget}）"
            )

    # --- write data JS (file:// 兼容) ---
    log("写出 data/*.js ...")
    data_dir = out / "data"
    writes = {
        "meta": meta,
        "prs": prs,
        "issues": issues,
        "commits": commits,
        "tags": tags,
        "releases": releases,
        "files": {"tree": files_meta, "contents": contents, "truncated": truncated},
        "branches": branches,
        "graph": graph,
    }
    stage_begin("写出数据", len(writes))
    # 收尾静默区：这段逐个写 data/*.js，中途断开会留下「部分 js 是新的、部分还是旧的」
    # 混合包（不损坏，但会让人误判导出结果）。只有几秒，用户感知不到延迟。
    # ⚠ 以后新增任何收尾写盘步骤，都必须一并包进这个 cancel_blocked 里。
    with cancel_blocked("写出数据阶段"):
        for i, (name, payload) in enumerate(writes.items(), 1):
            p = data_dir / f"{name}.js"
            p.write_text(js_assign(name, payload), encoding="utf-8")
            log(f"  {p.name}  {p.stat().st_size / 1024:.1f} KB")
            progress("写出数据", i, len(writes), p.name)

        # manifest for index.html script order
        (data_dir / "manifest.json").write_text(
            json.dumps(list(writes.keys()), ensure_ascii=False),
            encoding="utf-8",
        )

        log("")
        log("完成。请将整个目录拷入内网，双击 index.html 打开。")
        log(f"  路径: {out.resolve()}")

        # 可选：把本包登记进一个多仓库总览根目录（不传就不做任何事）
        if hub_root_arg and hub_rel:
            write_hub_root(Path(hub_root_arg), app_root() / "viewer", hub_rel)
            log("")
            log("已登记到总览页:")
            log(f"  入口: {(Path(hub_root_arg) / 'index.html').resolve()}")
            log(f"  清单: {(Path(hub_root_arg) / 'repos.js').resolve()}（项目名 {hub_rel}）")

    return out


def main():
    ap = argparse.ArgumentParser(description="导出 GitHub 仓库为内网只读静态站")
    ap.add_argument("--repo", default="", help="owner/name，例如 octocat/hello-world")
    ap.add_argument("--out", default=None, help="输出目录，默认 gh-mirror-<repo>-<date>")
    ap.add_argument("--token", default=None, help="GitHub Token（也可用环境变量 GITHUB_TOKEN）")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的输出目录")
    ap.add_argument("--incremental", action="store_true", default=True,
                    help="增量导出：复用上次 data 缓存，只拉有变化的 PR/Issue/Commit/文件（默认开启）")
    ap.add_argument("--full", dest="incremental", action="store_false",
                    help="强制全量重新拉取，不使用缓存")
    ap.add_argument("--max-prs", type=int, default=0, help="最多导出多少个 PR；0=全部")
    ap.add_argument("--max-issues", type=int, default=0, help="最多导出多少个 Issue；0=全部")
    ap.add_argument("--max-commits", type=int, default=100,
                    help="每轮从 GitHub 往回爬取的 commit 数（默认 100；缓存无限累积，旧的不删）")
    ap.add_argument("--max-tags", type=int, default=0, help="最多导出多少个 tag/release；0=全部")
    ap.add_argument("--max-branches", type=int, default=100,
                    help="最多导出多少个分支（默认 100；0=全部）")
    ap.add_argument("--max-branch-commits", type=int, default=100,
                    help="每个分支最多保留多少条「独有提交」（默认 100；0=全部）")
    ap.add_argument("--max-branch-diffs", type=int, default=30,
                    help="本轮最多为多少条分支独有 commit 拉逐条 diff（默认 30；0=不拉）")
    ap.add_argument("--no-branches", action="store_true",
                    help="完全不导出分支数据（branches.js 写空数组，查看器自动降级）")
    ap.add_argument("--max-file-bytes", type=int, default=400_000)
    ap.add_argument("--skip-details", action="store_true", help="不拉 PR/Issue 的 diff 与评论（更快）")
    ap.add_argument("--no-contents", dest="include_contents", action="store_false", default=True,
                    help="不缓存源码文件内容（只保留文件树）")
    ap.add_argument("--max-commit-diffs", type=int, default=None,
                    help="本轮最多新拉多少条 commit 的文件 diff（窗口内缺的优先，"
                         "窗口外历史条目用剩余额度）；0 或不传=不限"
                         "（按窗口条数 + 缓存条数封顶）")
    ap.add_argument("--no-assets", action="store_true",
                    help="不下载图片资源（README / PR / Issue 正文图片将无法离线显示）")
    ap.add_argument("--hub-root", default=None,
                    help="多仓库总览根目录：导出完成后把本项目登记进该目录的 repos.js，"
                         "并在缺文件时铺好总览入口页。必须是 --out 的上级目录。"
                         "不传则完全不改动上级目录")
    ap.add_argument("--check-full", action="store_true",
                    help="不导出，改为检查 --out 指向的镜像包是否完整（联网比对远端），"
                         "结果写到包里 log/ 下的 full-check.json / full-check.md")
    ap.add_argument("--check-offline", action="store_true",
                    help="配合 --check-full：只查包自身的空洞与历史断链，不联网")
    # 版本号只有 VERSION 一个来源，不在别处再写一份字面量。
    ap.add_argument("--version", action="version", version=VERSION)
    args = ap.parse_args()

    if args.check_full:
        # 检查模式：不创建目录、不写 data/*.js，只读现有包并写两份报告
        import fullcheck

        if not args.out:
            log("错误: --check-full 必须配合 --out 指定要检查的镜像包目录")
            sys.exit(1)
        try:
            report = fullcheck.run(args)
        except ExportCancelled:
            log("\n已中断检查")
            raise
        except KeyboardInterrupt:
            log("\n已取消")
            sys.exit(130)
        # 结论不完整时用非零退出码，便于脚本里判断（0=完整/无问题）
        sys.exit(0 if (report.get("summary") or {}).get("status") == "complete" else 2)

    if not args.out:
        slug = args.repo.replace("/", "-")
        date = datetime.now().strftime("%Y%m%d")
        args.out = f"gh-mirror-{slug}-{date}"

    try:
        export(args)
    except KeyboardInterrupt:
        log("\n已取消")
        sys.exit(130)
    except Exception as e:
        log(f"\n导出失败: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
