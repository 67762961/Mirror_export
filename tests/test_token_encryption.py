# -*- coding: utf-8 -*-
"""Token 的加密存储（DPAPI）与缓存结构 v3。

守的契约（改 `gui_core.encrypt_token` / `decrypt_token` / `_encode_tokens` /
`_decode_profile_token` / `save_cache` / `load_cache` 前先读）：

1. **磁盘上不出现明文 Token**：落盘的是 `token_enc`（`dpapi:` 前缀），
   内存里的 `token` 字段不进文件。
2. **读写是对称的**：`save_cache` 加密 → `load_cache` 解密 → 得到原文。
3. **v2 旧格式无感迁移**：文件里是明文 `token` 时直接可用，并顺手加密写回。
4. **解密失败只丢 Token**：换机器 / 换 Windows 用户 / 缓存被别的账户加密时，
   `repo` / `out` / 上限 / 选项**全部照常可用**，只有 Token 置空并标记需重填。
   绝不能抛异常——`load_cache` 的 `except` 会把整份缓存隔离成 `.bad`，
   用户会看到「0 个组合」且不知原因。
5. **非 Windows 退回明文**：不假装加密过，也不因为缺 `win32crypt` 就崩。

DPAPI 相关用例在非 Windows 上自动 skip；明文回落的用例在所有平台都跑。
全部离线，只写临时目录。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import gui_core  # noqa: E402

_PLAIN = "github_pat_11ABCDEFG0123456789"


def _profile(**kw):
    base = {"name": "A", "repo": "owner/repo", "out": "D:/mirror/repo",
            "token": _PLAIN, "max_prs": 80}
    base.update(kw)
    return base


class _CacheFileMixin(unittest.TestCase):
    """把 TOKEN_CACHE_FILE 换到临时目录，别碰开发机的真实缓存。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = gui_core.TOKEN_CACHE_FILE
        gui_core.TOKEN_CACHE_FILE = Path(self._tmp.name) / "gh_token_cache.json"

    def tearDown(self):
        gui_core.TOKEN_CACHE_FILE = self._saved
        self._tmp.cleanup()

    def _write_raw(self, obj):
        gui_core.TOKEN_CACHE_FILE.write_text(
            json.dumps(obj, ensure_ascii=False), encoding="utf-8")

    def _read_raw(self):
        return json.loads(gui_core.TOKEN_CACHE_FILE.read_text(encoding="utf-8"))


class DpapiRoundtripTest(_CacheFileMixin):
    """加密/解密的往返与落盘形态。"""

    def setUp(self):
        super().setUp()
        if not gui_core.token_cache_is_encrypted():
            self.skipTest("本机没有 win32crypt，跳过 DPAPI 用例")

    def test_encrypt_decrypt_roundtrip(self):
        enc = gui_core.encrypt_token(_PLAIN)
        self.assertTrue(enc.startswith("dpapi:"), "必须带 dpapi: 前缀")
        self.assertNotIn(_PLAIN, enc, "密文里不能出现明文")
        plain, needs_refill = gui_core.decrypt_token(enc)
        self.assertEqual(plain, _PLAIN)
        self.assertFalse(needs_refill)

    def test_save_writes_token_enc_not_plaintext(self):
        """落盘不能有明文：既不能有 `token` 键，整个文件也不能包含明文串。"""
        self.assertTrue(gui_core.save_cache(
            {"version": 3, "profiles": [_profile()], "active": "A"}))

        raw_text = gui_core.TOKEN_CACHE_FILE.read_text(encoding="utf-8")
        self.assertNotIn(_PLAIN, raw_text, "文件里出现了明文 Token")
        p = self._read_raw()["profiles"][0]
        self.assertIn("token_enc", p)
        self.assertNotIn("token", p)
        self.assertTrue(p["token_enc"].startswith("dpapi:"))

    def test_save_then_load_returns_plaintext(self):
        gui_core.save_cache({"version": 3, "profiles": [_profile()], "active": "A"})
        got = gui_core.load_cache()["profiles"][0]
        self.assertEqual(got["token"], _PLAIN)
        self.assertEqual(got["repo"], "owner/repo")
        self.assertEqual(got["max_prs"], 80)

    def test_empty_token_is_not_persisted(self):
        """空 Token 不该写出空的 token_enc（保持文件干净）。"""
        gui_core.save_cache({"version": 3, "profiles": [_profile(token="")],
                             "active": "A"})
        p = self._read_raw()["profiles"][0]
        self.assertNotIn("token_enc", p)
        self.assertNotIn("token", p)


class MigrationTest(_CacheFileMixin):
    """v2 明文 → v3 密文的无感迁移。"""

    def test_v2_plaintext_is_readable(self):
        """v2 文件（明文 token）读出来就能用，不受加密改造影响。"""
        self._write_raw({"version": 2, "profiles": [_profile()], "active": "A"})
        got = gui_core.load_cache()["profiles"][0]
        self.assertEqual(got["token"], _PLAIN)

    def test_v2_is_migrated_to_v3_on_load(self):
        if not gui_core.token_cache_is_encrypted():
            self.skipTest("本机没有 win32crypt，迁移只会写明文")
        self._write_raw({"version": 2, "profiles": [_profile()], "active": "A"})
        gui_core.load_cache()          # 触发一次迁移写回

        raw = self._read_raw()
        self.assertEqual(raw["version"], 3, "迁移后版本号应升到 3")
        p = raw["profiles"][0]
        self.assertIn("token_enc", p)
        self.assertNotIn("token", p)
        # 迁移不能丢数据
        self.assertEqual(gui_core.load_cache()["profiles"][0]["token"], _PLAIN)


class DecryptFailureTest(_CacheFileMixin):
    """解不开时只丢 Token，其它字段照常。"""

    def test_garbage_ciphertext_leaves_token_empty(self):
        self._write_raw({"version": 3, "profiles": [
            {"name": "B", "repo": "owner/other", "out": "D:/m/x",
             "token_enc": "dpapi:NOT_A_REAL_CIPHERTEXT", "max_prs": 55}],
            "active": "B"})
        got = gui_core.load_cache()["profiles"][0]
        self.assertEqual(got["token"], "")
        self.assertTrue(got.get("token_needs_refill"), "要标记「需要重填」")

    def test_decrypt_failure_keeps_other_fields(self):
        self._write_raw({"version": 3, "profiles": [
            {"name": "B", "repo": "owner/other", "out": "D:/m/x",
             "token_enc": "dpapi:NOT_A_REAL_CIPHERTEXT", "max_prs": 55,
             "skip_details": True}], "active": "B"})
        got = gui_core.load_cache()["profiles"][0]
        self.assertEqual(got["repo"], "owner/other")
        self.assertEqual(got["out"], "D:/m/x")
        self.assertEqual(got["max_prs"], 55)
        self.assertTrue(got["skip_details"])

    def test_decrypt_failure_does_not_quarantine_cache(self):
        """解不开不等于文件损坏：不能把整份缓存隔离成 .bad。"""
        self._write_raw({"version": 3, "profiles": [
            {"name": "B", "repo": "o/r", "token_enc": "dpapi:XX"}], "active": "B"})
        data = gui_core.load_cache()
        self.assertEqual(len(data["profiles"]), 1, "不能返回空配置")
        bad = gui_core.TOKEN_CACHE_FILE.with_name(
            gui_core.TOKEN_CACHE_FILE.name + ".bad")
        self.assertFalse(bad.exists(), "不该产生 .bad 隔离文件")

    def test_token_needs_refill_is_not_written_to_disk(self):
        """`token_needs_refill` 是纯内存标记，不能被持久化。"""
        self._write_raw({"version": 3, "profiles": [
            {"name": "B", "repo": "o/r", "token_enc": "dpapi:XX"}], "active": "B"})
        data = gui_core.load_cache()
        gui_core.save_cache(data)
        raw = self._read_raw()
        self.assertNotIn("token_needs_refill", raw["profiles"][0])


class PlaintextFallbackTest(_CacheFileMixin):
    """没有 DPAPI 时如实写明文（所有平台都跑）。"""

    def test_encrypt_token_returns_plaintext_without_dpapi(self):
        orig = gui_core._DPAPI_AVAILABLE
        gui_core._DPAPI_AVAILABLE = False
        try:
            self.assertEqual(gui_core.encrypt_token(_PLAIN), _PLAIN)
        finally:
            gui_core._DPAPI_AVAILABLE = orig

    def test_save_keeps_plaintext_when_dpapi_unavailable(self):
        """无 DPAPI 时不假装加密过：写的是明文 `token`，不是伪 `token_enc`。"""
        orig = gui_core._DPAPI_AVAILABLE
        gui_core._DPAPI_AVAILABLE = False
        try:
            gui_core.save_cache({"version": 3, "profiles": [_profile()],
                                 "active": "A"})
            p = self._read_raw()["profiles"][0]
            self.assertNotIn("token_enc", p, "不能写出伪密文")
            self.assertEqual(p.get("token"), _PLAIN)
        finally:
            gui_core._DPAPI_AVAILABLE = orig

    def test_decrypt_token_passthrough_for_plaintext(self):
        plain, needs_refill = gui_core.decrypt_token("ghp_plain")
        self.assertEqual(plain, "ghp_plain")
        self.assertFalse(needs_refill)


if __name__ == "__main__":
    unittest.main()
