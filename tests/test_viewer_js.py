# -*- coding: utf-8 -*-
"""查看器前端的注入面：markdown 链接协议、白名单属性、标签颜色。

这是 `viewer/js/app.js` 的第一个自动化测试文件。它守的契约（改 `viewer/js/app.js`
顶部的 `safeUrl` / `sanitizeHtml` / `mdLink` / `labelHtml` 之前先读）：

1. **markdown 渲染出的 `<a href>` 必须过 `safeUrl()`**。正文来自被镜像仓库，
   是外部输入；`esc()` 只转义 `& < > "`，挡不住 `javascript:` / `data:` / `vbscript:`。
2. **不合法时不生成链接，只留已转义文本**。留一个 `href` 为空的 `<a>` 会让右键菜单
   多出「在新标签打开」的无效项，所以断言钉的是「不含 `<a`」而不是「href 不是 javascript:」。
3. **`SAFE_ATTRS` 不含 `id` / `name`**，避免正文节点冒充页面自身控件。
4. **标签颜色只认 6 位 hex** —— 它不经 `sanitizeHtml()` 就直接进了 `style` 属性。

## 为什么不用 npm / jest

仓库承诺「内网只需浏览器，不依赖 Node」（README / AGENTS 多处强调）。这里用
`subprocess` 起一个 `node` 子进程、在 `vm` 里执行**真实的** `viewer/js/app.js`，
不引入任何依赖、不新增 `package.json`；没有 Node 的机器自动 `skip`，不破坏
「346 用例全绿」的基线。

## 为什么不用正则抽取函数源码

`viewer/js/app.js` 是 CRLF 行尾、且含 12 个字面 NUL 字符（`\\u0000HB0\\u0000`
占位符），函数体还有嵌套大括号。按函数名做正则抽取既脆又难维护，增删一个函数
就会让测试失效。改为「注入一行导出尾巴 + 假 `window`/`document` + `vm` 执行整个文件」，
不依赖源码排版、也不改仓库文件（注入只在子进程内存里）。

两个必须铺的桩（少一个整个文件都加载不起来）：
- `URLSearchParams`：`app.js` 顶部用它解析 `?embed=` / `?view=` / `?num=`；
- `document.readyState = "loading"`：让 `boot()` 挂到 `DOMContentLoaded` 而不立即执行，
  否则它会去读写假 DOM 里的 `$("#brand-title")`。

全部离线，不联网，不写项目目录。
"""

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "viewer" / "js" / "app.js"

# 注入到 IIFE 收尾前的导出语句：把待测函数挂到 globalThis 上。
# 只影响子进程内存里的那份字符串，不改仓库文件。
_EXPORT_HOOK = "  globalThis.__T = { esc, safeUrl, mdInline, labelHtml, sanitizeHtml, mdHref };\n"

# 子进程脚本：铺桩 → 执行注入后的 app.js → 跑全部断言 → 把结果以 JSON 打到 stdout。
# 断言写在 Python 侧，这里只负责「把真实输出算出来」。
_RUNNER = r"""
const fs = require("fs");
const vm = require("vm");

const payload = JSON.parse(fs.readFileSync(0, "utf8"));

// 桩：app.js 顶部会读 URLSearchParams；boot() 要能安全跳过。
global.window = { GH_DATA: {}, location: { search: "", href: "file:///mirror/index.html" } };
global.document = {
  readyState: "loading",
  addEventListener() {},
  querySelector() { return null; },
  querySelectorAll() { return []; },
  getElementById() { return null; },
  createElement() { return {}; },
};
global.URLSearchParams = URLSearchParams;

let api;
try {
  vm.runInThisContext(payload.source, { filename: payload.filename });
  api = globalThis.__T;
  if (!api) throw new Error("注入的导出钩子没有生效");
} catch (e) {
  process.stdout.write(JSON.stringify({ load_error: String(e && e.stack || e) }));
  process.exit(0);
}

const out = { load_error: null, results: {} };
for (const [name, expr] of Object.entries(payload.calls)) {
  try {
    // expr 是 JS 表达式，作用域里有 api
    out.results[name] = { ok: true, value: String(eval(expr)) };
  } catch (e) {
    out.results[name] = { ok: false, error: String(e && e.message || e) };
  }
}
process.stdout.write(JSON.stringify(out));
"""


def _node_bin() -> str | None:
    return shutil.which("node")


def _node_major(exe: str) -> int:
    """取 node 主版本号；取不到就当 0（触发 skip 而不是误判）。"""
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30)
        v = (r.stdout or "").strip().lstrip("v")
        return int(v.split(".")[0])
    except Exception:
        return 0


class ViewerJsInjectionTest(unittest.TestCase):
    """markdown 链接 / 白名单属性 / 标签颜色的注入面。"""

    # 待跑的表达式的期望值由各用例断言，这里只登记「要算哪些值」。
    # 键名即用例名，值是以 api 为作用域的 JS 表达式。
    CALLS = {
        # ---- markdown 链接：非法协议不得产出 <a> ----
        "md_javascript": 'api.mdInline("[点我](javascript:alert(1))")',
        "md_javascript_angle": 'api.mdInline("[点我](<javascript:alert(1)>)")',
        "md_javascript_mixed_case": 'api.mdInline("[点我](JaVaScRiPt:alert(1))")',
        "md_data": 'api.mdInline("[点我](data:text/html;base64,PHNjcmlwdD4=)")',
        "md_vbscript": 'api.mdInline("[点我](vbscript:msgbox(1))")',
        # ---- markdown 链接：正常链接必须保留 ----
        "md_https": 'api.mdInline("[点我](https://example.com/a)")',
        "md_relative": 'api.mdInline("[点我](./docs/x.md)")',
        "md_anchor": 'api.mdInline("[点我](#pr-1)")',
        "md_mailto": 'api.mdInline("[点我](mailto:a@b.c)")',
        # ---- autolink 与裸 URL ----
        "md_autolink": 'api.mdInline("<https://example.com/x>")',
        "md_bare_url": 'api.mdInline("见 https://example.com/y 结束")',
        # ---- 正文原始 HTML 的白名单属性 ----
        "san_div_id": 'api.sanitizeHtml(\'<div id="hover-card">x</div>\')',
        "san_a_name": 'api.sanitizeHtml(\'<a name="anchor">x</a>\')',
        "san_keeps_attrs": 'api.sanitizeHtml(\'<p class="ok" title="t">x</p>\')',
        "san_keeps_href": 'api.sanitizeHtml(\'<a href="https://example.com/a">x</a>\')',
        # ---- 标签颜色 ----
        "label_injected": 'api.labelHtml([{ name: "x", color: "red;background:url(javascript:1)" }])',
        "label_nonsense": 'api.labelHtml([{ name: "x", color: "12345" }])',
        "label_valid": 'api.labelHtml([{ name: "x", color: "d73a4a" }])',
        "label_missing": 'api.labelHtml([{ name: "x" }])',
    }

    @classmethod
    def setUpClass(cls):
        node = _node_bin()
        if node is None:
            raise unittest.SkipTest("本机没有 node，跳过前端用例")
        major = _node_major(node)
        if major < 16:
            raise unittest.SkipTest("node 版本过老（%s），跳过前端用例" % major)

        if not APP_JS.exists():
            raise unittest.SkipTest("找不到 viewer/js/app.js")

        src = APP_JS.read_text(encoding="utf-8")
        # 注入导出钩子：接在 IIFE 收尾之前，作用域仍在 IIFE 内，能读到局部函数。
        tail = "})();"
        at = src.rfind(tail)
        if at < 0:
            raise AssertionError("viewer/js/app.js 里找不到 IIFE 收尾，无法注入导出钩子")
        instrumented = src[:at] + _EXPORT_HOOK + src[at:]

        payload = json.dumps(
            {"source": instrumented, "filename": str(APP_JS), "calls": cls.CALLS},
            ensure_ascii=False,
        )
        proc = subprocess.run(
            [node, "-e", _RUNNER],
            input=payload.encode("utf-8"),
            capture_output=True,
            timeout=120,
        )
        if proc.returncode != 0:
            raise AssertionError(
                "node 子进程异常退出：%s\n%s"
                % (proc.returncode, proc.stderr.decode("utf-8", "replace")[:4000])
            )
        try:
            cls._result = json.loads(proc.stdout.decode("utf-8"))
        except Exception as exc:  # pragma: no cover - 子进程输出异常
            raise AssertionError(
                "无法解析 node 输出：%s\nstdout=%r\nstderr=%r"
                % (exc, proc.stdout[:2000], proc.stderr[:2000])
            )

        if cls._result.get("load_error"):
            raise AssertionError("app.js 加载失败：%s" % cls._result["load_error"])

    def _value(self, name):
        r = self._results().get(name)
        self.assertIsNotNone(r, "没有算出 %s，检查 CALLS 登记" % name)
        self.assertTrue(r.get("ok"), "%s 求值失败：%s" % (name, r.get("error")))
        return r["value"]

    def _results(self):
        return self._result.get("results") or {}

    # ---------------- 1. markdown 链接：非法协议 ----------------
    def test_javascript_href_is_not_linked(self):
        self.assertNotIn("<a", self._value("md_javascript"))

    def test_angle_wrapped_javascript_is_not_linked(self):
        self.assertNotIn("<a", self._value("md_javascript_angle"))

    def test_case_insensitive_javascript_is_not_linked(self):
        self.assertNotIn("<a", self._value("md_javascript_mixed_case"))

    def test_data_href_is_not_linked(self):
        self.assertNotIn("<a", self._value("md_data"))

    def test_vbscript_href_is_not_linked(self):
        self.assertNotIn("<a", self._value("md_vbscript"))

    # 非法链接丢链接之后，正文文本本身必须还在（不能连字一起吃掉）
    def test_illegal_link_keeps_visible_text(self):
        self.assertIn("点我", self._value("md_javascript_angle"))

    # ---------------- 2. markdown 链接：正常链接不得误伤 ----------------
    def test_https_href_is_still_linked(self):
        self.assertIn('<a href="https://example.com/a"', self._value("md_https"))

    def test_relative_href_is_still_linked(self):
        self.assertIn('<a href="./docs/x.md"', self._value("md_relative"))

    def test_anchor_href_is_still_linked(self):
        self.assertIn('<a href="#pr-1"', self._value("md_anchor"))

    def test_mailto_href_is_still_linked(self):
        self.assertIn('<a href="mailto:a@b.c"', self._value("md_mailto"))

    def test_autolink_is_still_linked(self):
        self.assertIn('<a href="https://example.com/x"', self._value("md_autolink"))

    def test_bare_url_is_still_linked(self):
        self.assertIn('<a href="https://example.com/y"', self._value("md_bare_url"))

    # ---------------- 3. 白名单属性 ----------------
    def test_sanitize_drops_id_attribute(self):
        out = self._value("san_div_id")
        self.assertNotIn("id=", out)
        self.assertIn("x", out)          # 标签本身与文本保留

    def test_sanitize_drops_name_attribute(self):
        out = self._value("san_a_name")
        self.assertNotIn("name=", out)
        self.assertIn("x", out)

    def test_sanitize_keeps_ordinary_attributes(self):
        self.assertIn('class="ok"', self._value("san_keeps_attrs"))
        self.assertIn('title="t"', self._value("san_keeps_attrs"))

    def test_sanitize_keeps_safe_href(self):
        self.assertIn('href="https://example.com/a"', self._value("san_keeps_href"))

    # ---------------- 4. 标签颜色 ----------------
    def test_label_color_injection_is_sanitized(self):
        out = self._value("label_injected")
        self.assertNotIn("url(", out)
        self.assertIn("background:#6e7681;", out)     # 回落默认灰

    def test_label_non_hex_color_falls_back(self):
        out = self._value("label_nonsense")
        self.assertIn("background:#6e7681;", out)

    def test_label_valid_color_is_kept(self):
        self.assertIn("background:#d73a4a;", self._value("label_valid"))

    def test_label_missing_color_uses_default(self):
        self.assertIn("background:#6e7681;", self._value("label_missing"))


if __name__ == "__main__":
    unittest.main()
