# -*- coding: utf-8 -*-
"""图片段并发化后的契约。

改 `download_repo_images` / `download_body_images` 前先读：

1. **只有主线程能写盘**。导出全程只有一个写者，子线程写文件会在中断时
   留下半个文件，也会让 `assets/.index.json` 与磁盘实际文件对不上。
2. **中断时索引仍要落盘**（`finally` 里 `save_asset_index`）。已下好的图
   下一轮才能命中复用，否则全部重下——这条在 PR-1 之前就有，别弄丢。
3. **命中复用的不重复下载**，也不应被算进「新下」计数。
4. 进度分子是「已处理条数」，命中复用与失败的都要计入。

全部离线，不联网。
"""

import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import export as ex  # noqa: E402


def _blob(path, sha="s1", size=100):
    return {
        "path": path, "type": "blob", "sha": sha, "size": size,
        "url": f"https://api.github.com/repos/o/r/git/blobs/{sha}",
    }


class _Base(unittest.TestCase):
    def setUp(self):
        ex.reset_cancel()
        self._orig_workers = ex.PARALLEL_WORKERS
        self._orig_gate = ex._GATE
        self._orig_sleep = ex._sleep
        self._orig_http_get = ex.http_get
        ex.PARALLEL_WORKERS = 4
        ex._GATE = ex._RateGate(1000.0)
        ex._sleep = lambda *_a, **_k: None
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        self.addCleanup(self._restore)

    def _restore(self):
        ex.PARALLEL_WORKERS = self._orig_workers
        ex._GATE = self._orig_gate
        ex._sleep = self._orig_sleep
        ex.http_get = self._orig_http_get
        ex.reset_cancel()
        self.tmp.cleanup()


class MainThreadWriterTest(_Base):
    """核心约束：写盘只能在主线程。"""

    def test_all_writes_happen_on_main_thread(self):
        main_id = threading.get_ident()
        writer_ids = []

        def fake_get(url, token, accept=None):
            return b"\x89PNG\r\n\x1a\n" + b"x" * 20, {}

        ex.http_get = fake_get
        tree = [_blob(f"img/a{i}.png", sha=f"s{i}") for i in range(8)]

        # 包一层 write_bytes 记录调用线程
        orig_write = Path.write_bytes

        def spy_write(self, data):
            writer_ids.append(threading.get_ident())
            return orig_write(self, data)

        Path.write_bytes = spy_write
        try:
            n_new, n_skip = ex.download_repo_images(
                "o/r", "t", tree, self.out, stage="")
        finally:
            Path.write_bytes = orig_write

        self.assertEqual(n_new, 8)
        self.assertTrue(writer_ids, "应当真的写了文件")
        self.assertTrue(all(i == main_id for i in writer_ids),
                        "写盘必须全部在主线程，不能有 worker 写文件")

    def test_index_matches_files_on_disk(self):
        """`.index.json` 记的每个 path 都必须在磁盘上有对应文件。"""
        ex.http_get = lambda url, token, accept=None: (b"\x89PNG\r\n\x1a\n", {})
        tree = [_blob(f"img/a{i}.png", sha=f"s{i}") for i in range(5)]
        ex.download_repo_images("o/r", "t", tree, self.out, stage="")

        idx = ex.load_asset_index(self.out)
        self.assertEqual(len(idx), 5)
        for path, sha in idx.items():
            dst = self.out / "assets" / ex.asset_rel(path)
            self.assertTrue(dst.exists(), f"{path} 在索引里但磁盘上没有")
            self.assertGreater(dst.stat().st_size, 0)


class ReuseTest(_Base):
    """命中复用的不重复下载。"""

    def test_cached_images_are_not_refetched(self):
        calls = {"n": 0}

        def fake_get(url, token, accept=None):
            calls["n"] += 1
            return b"\x89PNG\r\n\x1a\n", {}

        ex.http_get = fake_get
        tree = [_blob(f"img/a{i}.png", sha=f"s{i}") for i in range(4)]

        # 第一轮：全下
        n_new, _ = ex.download_repo_images("o/r", "t", tree, self.out, stage="")
        self.assertEqual(n_new, 4)
        first_calls = calls["n"]

        # 第二轮：全部命中复用，一次请求都不该发
        calls["n"] = 0
        n_new2, n_skip2 = ex.download_repo_images(
            "o/r", "t", tree, self.out,
            prev_index=ex.load_asset_index(self.out), stage="")
        self.assertEqual(n_new2, 0)
        self.assertEqual(n_skip2, 4)
        self.assertEqual(calls["n"], 0, "命中复用不应发请求")
        self.assertEqual(first_calls, 4)

    def test_sha_change_triggers_refetch(self):
        """blob sha 变了要重下——这是增量判据。"""
        ex.http_get = lambda url, token, accept=None: (b"\x89PNG\r\n\x1a\n" + b"a", {})
        tree = [_blob("img/a.png", sha="old")]
        ex.download_repo_images("o/r", "t", tree, self.out, stage="")

        ex.http_get = lambda url, token, accept=None: (b"\x89PNG\r\n\x1a\n" + b"bb", {})
        tree2 = [_blob("img/a.png", sha="new")]
        n_new, n_skip = ex.download_repo_images(
            "o/r", "t", tree2, self.out,
            prev_index=ex.load_asset_index(self.out), stage="")
        self.assertEqual(n_new, 1, "sha 变了必须重下")
        self.assertEqual(n_skip, 0)


class FailureTest(_Base):
    """单张图片失败不能拖垮整段。"""

    def test_one_failure_does_not_stop_others(self):
        def fake_get(url, token, accept=None):
            if "bad" in url:
                raise RuntimeError("boom")
            return b"\x89PNG\r\n\x1a\n", {}

        ex.http_get = fake_get
        tree = [
            _blob("img/ok1.png", sha="a"),
            _blob("img/bad.png", sha="bad"),
            _blob("img/ok2.png", sha="c"),
        ]
        n_new, n_skip = ex.download_repo_images("o/r", "t", tree, self.out, stage="")
        self.assertEqual(n_new, 2, "另外两张应当成功")
        idx = ex.load_asset_index(self.out)
        self.assertNotIn("img/bad.png", idx, "失败的不能写进索引")

    def test_write_failure_is_caught(self):
        """落盘失败（只读盘 / 磁盘满）不能让整轮崩溃。"""
        ex.http_get = lambda url, token, accept=None: (b"\x89PNG\r\n\x1a\n", {})
        tree = [_blob("img/a.png")]

        orig_write = Path.write_bytes

        def boom(self, data):
            raise OSError("disk full")

        Path.write_bytes = boom
        try:
            n_new, _ = ex.download_repo_images("o/r", "t", tree, self.out, stage="")
        finally:
            Path.write_bytes = orig_write
        self.assertEqual(n_new, 0, "写失败的不能算新下")


class IndexOnCancelTest(_Base):
    """中断时索引必须落盘——PR-1 之前就有的契约。"""

    def test_index_saved_even_when_cancelled(self):
        # 先正常下一张，建立索引
        ex.http_get = lambda url, token, accept=None: (b"\x89PNG\r\n\x1a\n", {})
        ex.download_repo_images("o/r", "t", [_blob("img/a.png", sha="a")],
                                self.out, stage="")
        self.assertTrue((self.out / "assets" / ".index.json").exists())

        # 再跑一轮，中途中断
        def slow_get(url, token, accept=None):
            ex.request_cancel()
            raise ex.ExportCancelled("用户中断")

        ex.http_get = slow_get
        tree = [_blob(f"img/b{i}.png", sha=f"b{i}") for i in range(5)]
        with self.assertRaises(ex.ExportCancelled):
            ex.download_repo_images("o/r", "t", tree, self.out, stage="")

        # 索引文件必须还在（哪怕内容没变）
        self.assertTrue((self.out / "assets" / ".index.json").exists(),
                        "中断后索引必须仍然存在，否则已下好的图全部重下")
        idx = ex.load_asset_index(self.out)
        self.assertIn("img/a.png", idx, "中断不应抹掉上一轮已下的记录")


class IndexSaveFailureCountedTest(_Base):
    """索引写盘失败必须被计数，不能只在日志里留一行 [warn]。"""

    def setUp(self):
        super().setUp()
        ex._INDEX_SAVE_FAILED["n"] = 0
        self._orig_save = ex.save_asset_index
        ex.save_asset_index = lambda out, index: False

    def _restore(self):
        ex.save_asset_index = self._orig_save
        ex._INDEX_SAVE_FAILED["n"] = 0
        super()._restore()

    def test_repo_images_failure_counted(self):
        ex.http_get = lambda url, token, accept=None: (b"\x89PNG\r\n\x1a\n", {})
        ex.download_repo_images("o/r", "t", [_blob("img/a.png", sha="a")],
                                self.out, stage="")
        self.assertEqual(ex._INDEX_SAVE_FAILED["n"], 1)

    def test_body_images_failure_counted(self):
        ex.http_get = lambda url, token, accept=None: (b"\x89PNG\r\n\x1a\n", {})
        ex.download_body_images(["https://e.com/a.png"], "t", self.out, "o/r", [],
                                stage="")
        self.assertEqual(ex._INDEX_SAVE_FAILED["n"], 1)


class ProgressDenominatorTest(_Base):
    """进度分子必须是「已处理条数」，含命中复用与失败。"""

    def test_progress_reaches_total(self):
        ex.http_get = lambda url, token, accept=None: (b"\x89PNG\r\n\x1a\n", {})
        tree = [_blob(f"img/a{i}.png", sha=f"s{i}") for i in range(6)]

        reported = []
        orig_progress = ex.progress

        def spy(stage, done, total, note=""):
            reported.append((stage, done, total))
            return orig_progress(stage, done, total, note)

        ex.progress = spy
        try:
            ex.download_repo_images("o/r", "t", tree, self.out, stage="仓库图片")
        finally:
            ex.progress = orig_progress

        self.assertTrue(reported, "应当有进度上报")
        last = reported[-1]
        self.assertEqual(last[1], last[2],
                         f"进度没走完：{last[1]}/{last[2]}（分子应是已处理条数）")


if __name__ == "__main__":
    unittest.main()
