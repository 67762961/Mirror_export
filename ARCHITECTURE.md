# 项目架构与数据流地图

> 本文档描述当前版本中 Mirror_export 工具的整体架构、导出流水线、增量缓存机制、数据文件格式与查看器渲染边界。
> 任何修改导出逻辑、data 结构或查看器视图前，请先阅读本文档，确保变更不破坏 `export.py` → `data/*.js` → `viewer` 的链路。

## 1. 项目概述

本项目用于在外网把 GitHub 仓库导出为自包含静态站，拷入内网后双击 `index.html` 即可浏览。主要支持：

- 拉取 PR / Issue / Commit / Tag / Release / Branch / 文件树；
- 为 PR、Issue、Commit 拉取详情（diff、评论、文件列表）；
- Release 与上一 Tag 的 compare，并从 release body 关联 `#123` PR；
- 下载 README 等图片资源到本地 `assets/`；
- 下载 PR / Issue / Release 正文与评论中的外链图片到 `assets/externals/`，并写入 `meta.image_map`；
- 增量导出：复用上次缓存，只拉有变化的内容；
- 纯静态查看器：项目概览 / PR / Issue / Commit / Release / 版本对比 / 文件浏览 / README；
- 多仓库总览（可选）：多个镜像放在同一父目录时，父目录的 `index.html` 汇总所有仓库的
  打开中 PR / Issue、合并贡献墙与各项总数，并可切进任意一个项目页。

运行角色分离：

| 角色 | 环境 | 入口 |
|------|------|------|
| 外网导出 | 有 GitHub 访问 + Token | `export.py` 或 `app_gui.py` / `dist/Mirror_export.exe` |
| 内网浏览 | 无外网、无写权限 | 导出包内 `index.html` |

## 2. 顶层架构

```mermaid
flowchart LR
    TOKEN["GITHUB_TOKEN\n环境变量 / GUI"] --> EXP["export.py\n导出核心"]
    GUI["app_gui.py + ui/\nFluent 界面"] --> EXP
    CORE["gui_core.py\n组合缓存 / 进度解析 / 日志队列"] --> GUI
    API["api.github.com"] --> EXP
    EXP --> VIEW["viewer/\nindex.html + css + js"]
    EXP --> DATA["data/*.js\nwindow.GH_DATA"]
    EXP --> ASSETS["assets/\n图片 + .index.json"]
    DATA --> BROWSER["内网浏览器\nfile:// 打开"]
    VIEW --> BROWSER
    ASSETS --> BROWSER
```

### 目录结构

```
Mirror_export/
├── AGENTS.md                      项目要求与协作约定
├── ARCHITECTURE.md                架构与数据流说明
├── README.md                      使用说明
├── export.py                      导出核心（CLI + 库）
├── fullcheck.py                   全量检查（读现有包判定完整性，写 log/ 报告）
├── app_gui.py                      GUI 启动器（依赖自检 + QApplication）
├── gui_core.py                     与界面无关的公共逻辑（组合缓存 / 进度解析 / 日志队列）
├── ui/                             Fluent 界面层（PyQt6 + PyQt6-Fluent-Widgets）
│   ├── window.py                   主窗口与控制器（组合 / Token / 导出与检查线程 / 进度 / 锁定）
│   ├── panels.py                   导出页布局（表单卡片直排 + 底部操作栏与日志，无滚动区）
│   ├── widgets.py                  表单行 / 进度四段 / 操作栏 / 日志区 / 输入对话框
│   ├── theme.py                    设计令牌（间距、定宽、日志字体）
│   ├── theme_manager.py            深浅色（跟随系统 / 手动切换，QSettings 持久化）
│   └── icons.py                    窗口图标（复用 assets/icon.ico）
├── viewer/                        查看器模板（导出时复制到输出目录）
│   ├── index.html                 壳页面，按序加载 data/*.js 与 js/*.js
│   ├── css/app.css                GitHub Light 风格样式
│   ├── js/app.js                  路由、列表、详情、diff、文件树
│   ├── js/gitgraph.js             分支树泳道布局（纯函数，可 Node 单测）
│   └── hub/                       多仓库总览页模板（只在 --hub-root 时铺到父目录）
│       ├── index.html             总览壳页面（两层侧栏）
│       ├── hub.css                复用 app.css 的设计令牌
│       └── hub.js                 跨仓库加载 / 汇总 / 贡献墙 / 项目切换
├── tests/                         单元测试（标准库 unittest，无需第三方依赖）
│   ├── test_hub_root.py           清单读写、去重、原子替换、不覆盖用户改动
│   ├── test_hub_e2e.py            --hub-root 路径校验
│   ├── test_hub_real_pkgs.py      用本机真实镜像包验证登记链路
│   ├── test_stages.py             阶段表可切换（追加会让导出掉点，反面用例钉住）
│   ├── test_full_check.py         全量检查：离线判定、四态、总数探测、三路差集、报告
│   └── test_log_levels.py         日志分级只看行首标记（含 [检查] 行）
├── preview/                       本地演示包（无 GitHub 时可打开）
├── sample/                        示例数据（结构同 preview/data）
├── data/                          开发/调试用数据样例
├── assets/                        图标与 README 配图
├── dist/
│   └── Mirror_export.exe          打包后的 GUI 导出工具
│                                  （本机组合缓存不在 dist 里定死：默认同目录，
│                                   不可写时回落 %LOCALAPPDATA%\Mirror_export\，
│                                   打包成功时会被 build_exe 清掉）
└── _inspect_readme.py             辅助检查脚本
```

导出输出目录（可拷入 U 盘）：

```
gh-mirror-<owner>-<name>-<date>/
├── index.html
├── css/app.css
├── js/app.js
├── data/
│   ├── meta.js
│   ├── prs.js
│   ├── issues.js
│   ├── commits.js
│   ├── tags.js
│   ├── releases.js
│   ├── files.js
│   ├── branches.js
│   ├── graph.js
│   └── manifest.json
└── assets/
    ├── .index.json                path/blob sha + ext:<url> → 本地相对路径（增量判断）
    ├── externals/                 PR/Issue/Release 正文外链图片
    └── <repo images...>
```

跑过 `--check-full` 之后，包里会多一个 `log/` 目录（不是每次导出都生成）：

```
gh-mirror-<owner>-<name>-<date>/
├── index.html / css / js / data / assets   ← 查看器入口，包根只放这些
└── log/
    ├── full-check.json           检查结果（机器可读，schema 见 §4.1.1）
    └── full-check.md             检查报告（人读，可发给别人）
```

`log/` 既不在 `data/` 下、也不进 `manifest.json`：查看器完全不认识它，
删掉对整个镜像包毫无影响。放在子目录而不是包根，是为了让用户拷包 /
目录对照时不被两个报告文件干扰。

## 3. 数据流向

主导出链路如下：

```
Token + --repo owner/name + --out 目录
        ↓
export.export(args)
        ↓
1) 可选：load_previous_export / load_asset_index 读取增量缓存
2) GET /repos/{repo}                 → meta
3) tags + releases
4) 每个 release 对上一 tag compare   → compare.commits / files
      · base 按「该 release 的 tag_name 在 tags 列表里的下一个 tag」确定（不是用 release 下标）
      · tags 与 releases 数量/顺序不一致、或存在无 Release 的 tag 时也不会错位/自比
5) commits（本轮窗口 max_commits）
      · 缓存命中则复用
      · 需要时 GET /commits/{sha} 补 diff
      · 历史缓存中不在本轮窗口的 commit 一律保留
6) pulls?state=all&sort=created&direction=desc
      · 列表按编号从新到旧（创建顺序，大号在前）
      · updated_at 未变且已有 files → 整条复用
      · 否则拉 files / commits / comments
7) issues（过滤 pull_request，sort=created&direction=desc）
      · 列表按编号从新到旧
      · updated_at 未变且已有 comments → 复用
      · closed issue 尽量补 closed_by_pr（PR body 或 timeline）
8) git/trees?recursive=1
      · 文本且 size ≤ max_file_bytes 时缓存 contents
      · blob sha 未变则复用正文
9) download_repo_images → assets/（sha 未变则跳过）
10) collect_body_image_urls + resolve_attachment_aliases + download_body_images
      · 扫描 PR/Issue 正文与评论、Release body 中的 Markdown/HTML 图片 URL
      · 私有库 `github.com/user-attachments/assets/*` 直链常 404：经 GraphQL `bodyHTML`
        解析成 `private-user-images.githubusercontent.com/...?jwt=...` 再下载（JWT 约 5 分钟有效，导出时即时拉取）
      · 外链下载到 assets/externals/；树内 raw URL 直接映射已有 assets
      · 写出 meta.image_map：原始 URL → assets 相对路径（键仍是 markdown 里的原始 URL）
11) branches
      · GET /repos/{repo}/branches（--max-branches，默认 100）
      · 每个分支补 head 摘要（能从已导出的 commit 池取到就不发请求）
      · 增量复用判据含「主干 tip」（compare.base_sha == 本轮 main_tip）：ahead/behind 相对主干算，
        主干前进后必须重拉；旧缓存无 base_sha 视为不匹配
      · tip 已包含于主干历史 → 0 次 API，本地算 ahead=0 / behind（历史不完整时标注 behind_approx，
        前端据此显示「约 N」+ 近似提示，避免把下界当精确值）
      · 否则 1 次 GET /compare/{主干tip_sha}...{分支tip_sha}
        → ahead_by / behind_by / status / merge_base_commit
        → commits[]（slim，含 parents，上限 --max-branch-commits）
        → files[]（聚合差异；--skip-details 时为空）
        → truncated 判据为 total_commits > **保留条数 len(keep)**：
          同时覆盖「compare 单次返回上限」与「--max-branch-commits 主动裁剪」两种截断；
          另存 api_truncated 区分「因 API 上限截断」。前端显示 N / total
      · 分支列表是快照：上游删掉的分支本包不再保留（与 commit 的无限累积相反）
12) graph.js（提交池 + 引用表）
      · refs = 分支名/标签名 → sha（来自 branches / tags）
      · nodes = 非主干提交节点（compare 里的独有 commit）+ 悬空占位（stub）
      · **stub 不得覆盖已有真实记录的 sha**：release compare 的 commits 不进 graph.nodes，
        必须单独收集 `release_known` 再判断；否则空 stub 会在查看器 commitPool 的 Map 去重中
        遮蔽真实记录（老 tag 的提交列表变 0 条、详情页空标题）
      · 主干已导出的 sha **不重复存**：查看器运行时把 commits.js 与 graph.nodes 合并成一张表
      · 查看器合并时**非 stub 优先于 stub**（兼容旧包）
      · 每轮按线上重新派生，**不做跨轮累积**（与 branches 快照语义一致）；
        主干历史仍由 commits.js 无限累积，已合并提交不会丢
13) 分支独有 commit 逐条 diff（--max-branch-diffs，默认 30）
      · 只为真实节点（非 stub）补 diff，按 author_date 新→旧排序，预算优先给最近的提交
      · 上一轮 graph 节点里已有 diff 的按 sha 整块复用，且**不消耗预算**
      · 预算耗尽后剩余节点只保留骨架（图上不断链），不报错
        ↓
copy_viewer + 写出 data/*.js + manifest.json
```

## 4. 入口说明

### 4.1 `export.py`（核心）

```powershell
$env:GITHUB_TOKEN = "ghp_xxx"
python export.py --repo owner/name
python export.py --repo owner/name --out gh-mirror --force
python export.py --repo owner/name --skip-details --no-contents
python export.py --repo owner/name --full   # 强制全量
```

主要 CLI 参数：

| 参数 | 默认 | 含义 |
|------|------|------|
| `--repo` | 必填 | `owner/name` |
| `--out` | `gh-mirror-<repo>-<date>` | 输出目录 |
| `--token` | 环境变量 | 覆盖 `GITHUB_TOKEN` |
| `--incremental` / `--full` | 增量开 | 是否复用上次 `data` 缓存 |
| `--force` | 关 | 允许覆盖非空输出目录 |
| `--max-prs` / `--max-issues` / `--max-tags` | 0=不限（GUI 默认有上限，CLI 默认 0 表示尽量多） | 数量上限。**0 一律表示「不限」**；issues 的上限按「真正的 issue 数」计（边翻页边过滤 PR），不受 PR 占比影响 |
| `--max-branches` | 100 | 最多导出多少个分支；0=全部 |
| `--max-branch-commits` | 100 | 每个分支最多保留多少条「独有提交」；0=全部 |
| `--max-branch-diffs` | 30 | 本轮最多为多少条分支独有 commit 拉逐条 diff；0=不拉；`--skip-details` 时强制为 0 |
| `--no-branches` | 关 | 完全不导出分支数据（`branches.js` 写空数组，查看器自动降级） |
| `--max-commits` | 100 | 每轮从 HEAD 往回爬的 commit 窗口 |
| `--max-commit-diffs` | 窗口条数 + 缓存条数（实质不限） | 本轮最多新拉多少条 commit diff；0 = 不限 |
| `--max-file-bytes` | 400000 | 单文件正文缓存上限 |
| `--skip-details` | 关 | 不拉 diff/评论，更快；分支仍拉 ahead/behind/commits 骨架，仅跳过文件差异 |
| `--no-contents` | 关 | 只保留文件树，不缓存源码 |
| `--no-assets` | 关 | 不下载图片 |

关键函数：

- `http_get`：带 Bearer Token、重试、RateLimit 等待。**任何会 `continue` 重试的分支都必须
  更新 `last_err`**，否则重试耗尽后报错文案是 `... : None`（曾因 403/429 带 `reset` 的分支
  未赋值而出现），用户无法判断是限流、权限还是网络。两条出口（致命错误 / 重试耗尽）都要附
  可操作提示：401→Token 无效或过期；403→权限不足或限流；404→资源不存在或无权限；5xx→服务端错误。
  `409`（空仓库）等特殊码按普通 HTTP 错误处理，不做无限重试。
- **重试的分支顺序（踩过，别动）**：`except HTTPError` → `except URLError` →
  `except (http.client.HTTPException, OSError)`。三者是层层包含关系
  （`HTTPError ⊂ URLError ⊂ OSError`），把兜底那条写到前面会让前两条永远不执行，
  限流等待与 401/403/404 提示**静默失效**，没有任何报错。
- **传输层中断必须重试**：`http.client.IncompleteRead` 的链是
  `IncompleteRead → HTTPException → Exception`，**不在 `HTTPError`/`URLError` 里**。
  只接后两者时，「响应正文没读完」会一次都不重试直接冒泡打死整轮导出
  （现场实测：拉 PR 列表 `IncompleteRead(725407 bytes read, 58291 more expected)`）。
  同族还有 `RemoteDisconnected` / `BadStatusLine` / `LineTooLong` / `NotConnected` / 超时，
  统一由最后一个分支接住、`[warn]` 记一行「第 N/M 次，重试」再退避。
  `graphql_post` 有同一处结构，也必须有这个分支。
  错误文案用 `_transport_hint()`（按异常类型）与 `_http_error_hint()`（按状态码）拼。
  `tests/test_http_retry.py` 守着重试生效与分支顺序两件事。
- `paginate`：`per_page=100` 翻页，`max_items<=0` 表示尽量拉全；

**网络层（改 `_fetch_once` / `_POOL_HOSTS` / `_rate_limit_wait` 前先读）**

三条互相独立的能力，都挂在 `_fetch_once` 这一个 seam 上：

| 能力 | 实现 | 实测收益 |
|------|------|----------|
| 响应压缩 | `Accept-Encoding: gzip` + `_gzip_decode` | 带宽降到 1/4~1/6 |
| 连接复用 | `_HttpPool`（按 host 复用 HTTPS 连接，含代理隧道） | 走代理时 234ms → 97ms/请求 |
| 限流三段式 | `_rate_limit_wait` | 抖动不再打死整轮 |

**gzip 的三个解压接入点缺一不可**：`http_get` 成功路径、`http_get` **错误路径**
（`HTTPError` 的 body 同样是 gzip 的，漏了会让错误提示变一片乱码）、`graphql_post`。
`_gzip_decode` 解码失败时**成功路径必须抛 `GzipDecodeError`**（由重试循环接住），
只有「拼错误详情」的路径（`http_get` / `graphql_post` 的 `except HTTPError` 内）
允许 `strict=False` 回退成明文——那几处只取前 300 字，best-effort 是对的。
**回退成明文在成功路径上是致命的**：得到的仍是 gzip 字节，`json.loads` /
`decode("utf-8")` 抛的 `UnicodeDecodeError` 不被任何 `except` 覆盖。
失败形态有三：`gzip.BadGzipFile`
（少数代理声明 gzip 却发明文）、`EOFError`（流被截断）、`zlib.error`（deflate
结构损坏，**不是 `OSError` 子类**）。漏掉第三种时，一次坏流会穿过 `http_get` /
`graphql_post` 的三层 `except`：串行段直接整轮退出，`parallel_map` 段只留一行
`[warn]` 并让该条目落 `None`（静默缺数据）。
头名取值一律走 `_header_get`（大小写无关），因为 `dict(resp.headers)` 的键名大小写
由服务端决定。

> **图片下载刻意不加 gzip**：`_fetch_image_once` 按 `Content-Length` 判断是否超过
> `max_bytes`，而压缩后的长度与解压后不是一回事，加了会让「2MB 上限」语义错乱。

**连接池只给 `_POOL_HOSTS`（当前只有 `api.github.com`）开**，理由只有一条：
**`http.client` 不跟随重定向**。实测 `github.com/{owner}/{repo}/raw/...` 返回
302 + 空 body，而 `urlopen` 会自动跟到 `raw.githubusercontent.com` 拿到真内容。
图片走的正是这类地址（user-attachments / github.com 直链），进池等于静默拿到空文件。
API 端点不重定向，所以只给它开池。**往 `_POOL_HOSTS` 加 host 前必须确认它不重定向。**

池路径有三处必须手工处理，漏了都是**静默回归**：

1. 自己抛 `urllib.error.HTTPError`。漏了 `except HTTPError` 永远不触发，
   限流等待与 401/403/404 提示全部失效，**而且不报错**。
2. `HTTPError` 的 `fp` 传**已读出的正文**（`io.BytesIO`）。上层错误分支会调
   `e.read()` 取 detail，传 `None` 会让「403 限流」变成「AttributeError」。
3. 3xx 当错误抛，不能当内容返回——池只用于不重定向的 host，真收到 3xx 说明
   前提被打破了，要让它响亮地失败。

自愈：复用到对端已关的连接会暴露成 `RemoteDisconnected` / `BadStatusLine`，
此时丢连接、新建、**只重试一次**（再失败交给上层重试循环，它有退避与计数）。

**限流三段式**（`_rate_limit_wait`，官方 `rate-limits-for-the-rest-api`）：

1. 有 `Retry-After` → 按它等。**secondary rate limit 常常只给这个**
2. 否则 `X-RateLimit-Remaining == 0` → 按 `X-RateLimit-Reset` 等
3. 两者都没有 → 等 ≥60s

旧实现只做了第 2 段，于是「只带 Retry-After 的 403」走不到任何等待分支，
直接抛错打死整轮——现场表现是「网络一抖就失败，重跑又好了」。

第 3 段有个陷阱：**权限不足的 403 与限流的 403 响应头完全一样**（都是 403、
都没有 `Retry-After`）。所以必须读错误正文用 `_looks_like_rate_limit()` 确认，
否则一次「Token 没勾 repo 权限」会先白等 3×60s 才报错，用户以为程序卡死。

成功路径只在 `X-RateLimit-Remaining` **确实为 0** 时等待。旧实现是 `< 5`，但官方
明确说该值因多区域处理会忽高忽低、不可当精确值用（"avoid logic that depends on
an exact remaining count"），剩 4 次就干等一小时完全没必要。

> **已知边界**：GraphQL 的 primary limit 超限返回 **200 而不是 4xx**，只靠 body 里
> 的 `errors` 判断。本模块目前只处理它的 HTTP 4xx/5xx，200+errors 路径未接入限流
> 等待（GraphQL 请求量小，每包个位数，暂不构成瓶颈）。

**有界并发（改 `parallel_map` / `PARALLEL_WORKERS` / `PARALLEL_RATE` 前先读）**

并发只在 `parallel_map` 里实现一次，三段业务循环（Commit diff / 文件内容 /
图片）共用，**禁止各处自己 `ThreadPoolExecutor`**——每处各写一份，限速与中断
语义必然分叉。

**为什么必须配套限速**（实测两轮结论相反，这是整个改动最重要的前提）：

| 轮次 | 串行 | 4 路并发 | 结果 |
|------|------|----------|------|
| 第一轮 | 38.5s | 1.9s | 快 20 倍 |
| 第二轮 | 6.5s | 15.8s | **慢 2.4 倍** |

差别只在第二轮触发了 429，而「每个线程各自退避」等于 6 个线程轮流撞墙。
所以三件事缺一不可：

| 机制 | 实现 | 作用 |
|------|------|------|
| 有界并发 | `PARALLEL_WORKERS = 6` | 不让请求一次性涌出去 |
| 全局限速 | `_RateGate`（所有 worker 共用一个） | 主动控速，尽量不去撞 |
| 429 全局降速 | `_RateGate.pause()`，经 `_rate_limit_backoff()` 在 3 处限流等待前调用 | 撞墙时整个池子一起停，不是各自重试；单次截断 90s，只覆盖「后续取号」 |

**三段循环统一的改造形态**（顺序不能颠倒）：

```
串行分拣（定分母 + 命中缓存先结算）→ 并行取数据 → 串行组装/落盘
```

各段的具体约束：

| 段 | 串行部分要做什么 | 并行部分只做什么 |
|----|------------------|------------------|
| Commit diff | 去重 + **消耗 `diff_budget`** | 打 `/commits/{sha}` |
| 文件内容 | 命中缓存写进 `contents` | 打 raw 请求 |
| 图片 | 命中复用、树内映射先结算 | 打 raw 请求 |

**`diff_budget` 必须在并发生效之前串行消耗**：原实现是
`if n_c_fetch < budget: ... n_c_fetch += 1`，串行时安全；并发时多个 worker
读到旧值，预算被突破，一次导出多拉几十条 diff——浪费配额且用户无感知。

**落盘永远在主线程**（`on_done` 回调里写）。这条从 PR-1 之前就成立，
并发化后更要守住：子线程写文件会在中断时留下半个文件，也会让
`assets/.index.json` 与磁盘实际文件对不上。

**命中缓存的条目要原样返回旧对象**，不能重建。重建会走 `map_commit()`，
它把 `files` 默认成 `[]`，于是「有 diff 但文件列表恰好为空」的条目会被
改写成「没抓过」，下一轮又去重拉一次。`build_entry` 用 `needs_fetch` 参数
区分这两种情况。

**中断仍是「200ms 内停」**：主线程自己消费结果队列、每轮都查中断，
命中即抛不等在途 worker（worker 是 daemon，最多跑完当前请求自灭）。
实测 201ms，与串行时一个 `CANCEL_SLICE` 相同。

> **`PARALLEL_WORKERS <= 1` 退化成串行语义**，调用方不写两条代码路径。
> 端到端实测（12 条 commit 详情）：串行 6.88s → 6 路 1.45s，顺序与内容逐条一致。

- `map_pr` / `map_issue` / `map_commit` / `map_file`：把 GitHub API 裁剪成镜像用的精简结构；
- `export()` 内 branches 段：分支清单 + 头部摘要 + 与默认分支对比，含纯落后分支的 0 请求快路径；
- `js_assign` / `parse_data_js`：`data/*.js` 写出与回读（增量合并的基础）；
- `load_previous_export` / `load_asset_index`：读取上次导出包；
- `download_repo_images`：按 blob sha 增量下载图片；
- `progress` / `stage_begin`：同时输出人类可读日志与 `__PROGRESS__{json}` 供 GUI 解析。

**进度协议（`__PROGRESS__`）**

导出的全部进度由 `export.py` 顶部的 `STAGES` 阶段表驱动。每个阶段有一个权重，
`progress()` 据此算出**全局加权百分比 `overall`**（0-100），GUI 直接使用该值驱动
进度条，因此整条进度是连续的，不会再出现「阶段切换时百分比重置 / 倒退」。

**两张表，靠 `set_stage_table(kind)` 整表切换，不许往同一张表里追加**：

| 表 | 用途 | 项数 |
|----|------|------|
| `STAGES` | 导出流水线 | 17 |
| `CHECK_STAGES` | 全量检查（`fullcheck.run()`） | 6 |

`_STAGE_ORDER` / `_STAGE_WEIGHT` / `_STAGE_INDEX` 由 `set_stage_table()` **原地改写**，
两个入口各切一次（`export()` 切 `"export"`、`fullcheck.run()` 切 `"check"`）。
表名拼错直接抛 `ValueError`，不静默降级成「进度条不动」。

> **为什么不能追加**：实测把检查阶段 `append` 进 `STAGES` 后，导出最后一帧的
> `overall` 从 100 掉到 96~98 —— 新追加的阶段从未被上报，却已经进了
> `live_weight` 的分母（`skipped_names` 只剔除「本轮确实跳过的」，不剔除
> 「还没走到的」）。日志完全正常，只有进度条永远差那一截，属于静默回归。
> `tests/test_stages.py` 用一条反面用例把这个坑钉住。

机器行字段：

| 字段 | 含义 |
|------|------|
| `stage` / `done` / `total` | 阶段名与阶段内计数（旧字段，含义未变） |
| `note` | 当前条目（文件名 / 图片 URL / PR 标题），GUI 截断显示 |
| `stage_idx` / `stage_n` | 当前阶段序号 / 本轮实际执行的阶段总数 |
| `overall` | 全局加权百分比，GUI 用它设置进度条 |

约定：

- **新增阶段必须在对应的阶段表中登记**（导出改 `STAGES`、检查改 `CHECK_STAGES`），
  否则该段进度会缺失（同时更新 AGENTS.md 的既有约定）。
- 为避免「边跑边改分母」导致百分比忽高忽低，分母按**本轮实际会执行的阶段**计算：
  出现在当前阶段之前、但本轮从未出现过的阶段视为跳过（`--no-assets` / `--skip-details`），
  其权重在分子与分母中一并剔除，`stage_idx` / `stage_n` 也按剔除后重新编号。
  `_LAST_OVERALL` 做单调保护，兜底保证百分比只增不减。
- `_SEEN_STAGES` / `_STAGE_DECLARED` / `_LAST_OVERALL` 都是**单轮状态**（模块级全局，
  进程启动时只初始化一次）。GUI 在同一进程内连续导出多个组合，因此 `export()` 开头
  必须调用 `reset_progress()` 清零（`set_stage_table()` 内部已包含这一步）：否则上一轮
  遗留的 100% 会被单调保护带进新一轮，首帧即显示 100%（切换组合后「进度条一下冲到
  100」的已知 bug），跳过阶段的折算也会失效。
- **命中缓存的条目也要计入 `done`**：PR / Issue / Commit / 图片在增量模式下大量复用缓存，
  若只在真正发起网络请求时上报，纯增量导出会出现进度条长时间不动。所有循环的上报点
  都放在 `continue` 之前。
- **进度分子的三条硬约束**（历史上都出过错，改 `progress()` 调用点前必须核对）：
  1. 上报点**不得被 `continue` 跳过**：一旦跳过，该轮 `done` 少记一次，阶段永远到不了
     `total`（GUI 停在 N-1/N）。稳妥写法是把上报提到循环体开头——先上报、再做过滤/`continue`。
  2. 分子必须是**已处理条数**（成功 + 失败 + 跳过 + 命中缓存都 `+1`），分母用**原始遍历条数**。
     用「去重后 / 成功数」当分子时，只要出现重复 sha、缺字段或请求失败，分子就永远小于分母
     （典型：`Commit diff` 曾用去重后的条数当分子，遇到重复 sha 就卡在 5/8）。
  3. 失败路径也要上报（带「（失败）」标记），否则该阶段（如「文件内容」，权重高）
     在最慢的一轮恰好零上报、进度条完全停住。
- 高频循环用 `make_throttle(1)` 做**每 1% 一次**的节流，避免刷爆 stdout 与 Tk 重绘；
  节流状态放在闭包里，`progress()` 自身保持无状态。`step_pct` **必须真正生效**
  （档位 = `pct // step`）：契约若失效，传 5/50 会静默退化为 1% 刷屏。
  阶段首尾（`done<=0` / `done>=total`）始终放行。
- 日志的人类可读格式（`  阶段 [done/total pct%] · note`）与 CLI 行为保持不变；
  GUI 与 exporter 版本错配时，任一方缺新字段都能退回旧逻辑，双向兼容。

### 4.1.1 全量检查（`fullcheck.py`）

判断一个**已经导出的镜像包**全不全，不重新拉一遍。它与导出是两条独立流水线：
`fullcheck.run(args)` 只读现有包、只写两份报告，不碰 `data/*.js` 与 `viewer/`。

```
--out 指向的镜像包
   → collect_local_facts()     读 data/*.js + assets/.index.json（复用 export.load_previous_export）
   → offline_items()           纯离线判定：详情空洞 / 历史断链 / 树与图片覆盖
   → probe_remote_totals()     GraphQL 一次拿 6 项 totalCount（REST Link 兜底）
   → apply_remote_totals()     合并成 完整 / 不完整 / 无法判断 / 已跳过
   → diff_commits() + diff_remote_tree()   列出「缺哪些」（compare / git/trees）
   → build_report() → log/full-check.json + log/full-check.md
```

**四态模型**（这是本模块的核心纪律，改判定前先读）：

| 状态 | 含义 | 触发条件 |
|------|------|----------|
| `complete` | 完整 | 远端总数拿到了，且本地不少 |
| `incomplete` | 不完整 | 有确凿证据：撞上限 / **开关已知为关时**的成功标记缺失 / 差集非空 / `tree.truncated` |
| `unknown` | 无法判断 | 远端取不到，或旧包没记录当时的参数、而这一项恰好只能靠参数判 |
| `skipped` | 已跳过 | 包是 `--skip-details` / `--no-contents` / `--no-assets` / `--no-branches` 导出的 |

**为什么必须四态**：现网的历史包都没有 `meta.options` / `limits.tags`，二态判定
会让新版一上线就把所有旧包标成「不完整」，用户从此不信这个按钮。

**旧包的判定粒度（P1-4，改判定前必读）**：不能因为 `meta` 缺 `options` 就把五项一律
判 `unknown`——那会把「664 条 commit 全部 `has_diff=true`」这种**正向证据**一起抹掉，
等于把「知道」说成「不知道」（与第一条纪律同源的反向错误）。判据是**逐条目、按证据
分级**的：

1. 条目自带成功标记（`files_fetched=true` / `has_diff=true` / …）或带非空内容 → `complete`；
2. 缺失只以「标记为 false / 键不存在」出现、而判断「跳过还是失败」所需的开关未知 → `unknown`；
3. 只有开关**已知且为关**时，缺失才是确凿的 `incomplete`。

| 条目 | 依赖的自述字段 | 缺该字段时 |
|------|----------------|-------------|
| `pr_details` / `commit_diffs` | `options.skip_details` | 有正向证据仍 `complete`；否则 `unknown` |
| `pr_comments` | `options.skip_details` | `unknown`（旧版从不抓 PR 评论） |
| `issue_comments` | `options.skip_details` | `comments==0` 仍 `complete`（上游权威值）；`comments>0` 无内容 → `unknown` |
| `files` | `options.include_contents` + `limits.file_bytes` | `include_contents` 未知且一个文本都没有 → `unknown`；`file_bytes` 未知且确有缺失 → `unknown`；两者都已知时缺失才是 `incomplete` |
| `images` / `body_images` | `options.no_assets` | 且 `assets/` 为空 → `unknown`；`assets/` 有文件 → 缺就是真缺。**两项各自独立判**：一项有缺不许把另一项的正向结论也拉成 `unknown` |
| `branches` | `options.no_branches` | 有正向证据仍按条数判；`branches==0` 且开关未知 → `unknown`（不许判「漏了 N 个」——那是 `--no-branches` 导出过的典型形态，`--no-branches` 远早于 `meta.options` 存在） |
| 条数类（`prs`/`issues`/`tags`/`releases`）+ `commits` 条数 | `limits` 里对应上限 | 状态不变（`local < remote` 是硬证据），只把「当前上限没撞到」改成「无法确认是否撞上限」 |

**`commits` 的 `unknown` 成因不许被远端覆盖**：离线判「包里没有可定位的主干 tip」
（`UC_PACKAGE`）之后，`apply_remote_totals` 只补 `remote` 数字，**保留原 `status` /
`reason` / `unknown_cause`**。否则成因会被改写成 `UC_REMOTE`，`brief` 就会建议
「联网再查」——而「包内没有 tip」联网永远解决不了。

判定所需的开关由 `collect_local_facts()` 的 `self_description` **逐字段三态**记录
（`true` / `false` / `null` = 不知道）：`skip_details` / `include_contents` /
`no_assets` / `no_branches` / `file_bytes`。现网 11 月的包**有 `limits`、没有 `options`**，
只看「整块有没有自述」会把 limits 里已知的那部分也一并作废，所以粒度必须是逐字段。

**两套完整性分开算，不许混成一个分数**：

| 概念 | 判据 | 需要联网 | 会因远端前进变红 |
|------|------|----------|------------------|
| 回溯完整性 | 从本地主干 tip 沿 `parents` 走，父提交在本地是否有**真实记录**（stub 占位不算） | 否 | 否 |
| 同步完整性 | 远端当前状态 vs 本地包 | 是 | 是（本意如此） |

**基准 sha 的硬约束**：文件树与图片的比对基准是**本地导出时的 tip**
（`graph.refs.branches[默认分支]`），不是远端 HEAD。拿 HEAD 去比，远端每推一次
本地就「少一堆文件」——那是假缺失，会把用户骗去重导一遍。

**提交缺口有两种「不全」，必须分开说**：`diff_commits()` 单次最多翻
`COMPARE_MAX_PAGES × COMPARE_PER_PAGE`（5×100）条。

- `capped=true`：翻到**页上限**还没翻完 → 真实缺口**可能更多**，报告不能说「正好 500 条」；
- `MISSING_KEEP=50`：清单只列前 50 条，但**总数是准的**。

`truncated` 保留为两者的总开关（「这份清单不完整」），`capped` 是新增的细分字段。
`total_commits` 缺失时**不能**用 `len(missing)` 当总数去比——那是恒等式，永远判不出截断。

**远端差集不得覆盖 `skipped`**：`--no-contents` / `--no-assets` 导出的包，远端当然
有本地没有的文件与图，那是选项决定的、不是洞。四态纪律②对**所有**合并路径成立
（`apply_remote_totals` 与 `apply_diffs` 都要守）。反过来 `unknown → incomplete` 是
**允许**的升级：一旦拿到「远端有、本地没有」的具体路径，就是确凿证据。
同理，「远端树全部覆盖」这句只对 `complete` 追加：`skipped` 与 `unknown` 都不能说。

**远端总数的接口选择**：`/issues` 是**游标分页**（`after=…`），实测响应里没有
`Link: rel="last"`，所以 issues 总数只能走 GraphQL `issues.totalCount`；
GraphQL 失败时该项记 `unknown`，**绝不拿本地条数顶上**。`/pulls`、`/tags`、
`/releases`、`/branches`、`/commits` 都能用 `Link` 兜底。

**报告字段**（`full-check.json`，`schema` 用于将来演进）：

| 字段 | 含义 |
|------|------|
| `repo` / `checked_at` / `schema` | 仓库、检查时间、报告结构版本 |
| `baseline.local_tip` / `remote_head` / `exported_at` / `offline_only` | 比对基准；`offline_only` 为真表示没联网 |
| `baseline.self_description` | 哪些「当时的参数」能确定读出：`limits` / `options` / `skip_details` / `include_contents` / `no_assets` / `no_branches` / `file_bytes`，**未知为 `null`** |
| `items[]` | `key` / `label` / `unit` / `local` / `remote` / `status` / `reason` / `missing` / `missing_count` / `hint` / `fix_param` / `fix_value` / `unknown_cause` |
| `summary` | 总状态 + `incomplete` / `unknown` / `skipped` / `complete` 四组键名 |
| `brief` | **两句话总结**：`level`（`warn` / `info` / `success`）+ `lines`（1~2 句） |

**`brief` 是界面提示条的唯一样本**（见 `fullcheck.brief()`）：有漏时第一句说漏了什么、
第二句说把哪个参数设到多少；没漏时一句话「全量检查通过，镜像已包含全部内容」。
界面只按 `level` 选颜色（黄 / 蓝 / 绿），**不在界面里另拼文案**。
其中「设到多少」来自条目的 `fix_param` / `fix_value`（结构化字段），
不从中文 `hint` 里抠字——抠字既不可靠也不可测。

条目固定 13 项：`commits` `prs` `issues` `tags` `releases` `branches`
`pr_details` `pr_comments` `issue_comments` `commit_diffs` `files` `images` `body_images`。
**离线也产满 13 项**：其中 `prs` / `issues` / `tags` / `releases` / `branches` 五项
只靠本地事实落不下来，一律 `unknown` + `unknown_cause=remote`（`--no-branches` 已知时为
`skipped`），总状态随之 `unknown`、`--check-full` 退出码 2。少产这五项会让 `summarize()`
只看得到 8 条本地全绿，从而盖出「检查通过」的假章。
`missing` 最多留 50 条（`MISSING_KEEP`），再多就该直接「重导一轮」而不是列清单。

`items[].unknown_cause` 只在 `status == unknown` 时出现，取值 `remote`（远端取不到）/
`legacy`（旧包无自述或旧版从未抓这类内容）/ `package`（包内缺判定基准）。
`brief()` 据它决定第二句说「联网再查」还是「重导一次」——**两种动作完全不同**，
旧包缺的是当时的参数，联网再查一百次也查不出来。

`SCHEMA_VERSION` 记录报告结构版本（当前 **3**；1→2 新增 `pr_comments`，2→3 是旧包
证据分级——追加 `baseline.self_description` 与 `items[].unknown_cause`，**纯追加**）。
外部脚本按 `key` 索引 `items`、忽略不认识的 key 即可，不要按数组下标取。

**报告不进 `data/`**：`manifest.json`、`viewer/index.html` 的 script 顺序、hub 统计
口径都按 `data/` 白名单走，多一个文件就要连带改三处，而内网查看器并不需要知道
检查结果。报告写盘包在 `cancel_blocked()` 里，与导出收尾同口径。

### 4.2 `app_gui.py` + `ui/`（外网图形界面，PyQt6 + PyQt6-Fluent-Widgets）

分层（改界面代码前先看清边界）：

| 文件 | 职责 |
|------|------|
| `app_gui.py` | 只做启动：补 `sys.path`、自检界面依赖（缺 PyQt6 / qfluentwidgets 时用 `MessageBoxW` 给出可操作提示，而不是 windowed exe 里「窗口一闪而退」）、创建 `QApplication` 并拉起主窗口 |
| `ui/window.py` | 主窗口与控制器：组合读写、Token 掩码、导出线程 / 检查线程、进度、控件锁定、对话框 |
| `ui/panels.py` | 导出页布局（表单卡片直排 + 底部操作栏 / 日志 / 状态栏，无滚动区） |
| `ui/widgets.py` | SectionCard（无标题卡片）/ FormRow / ProgressPanel / ActionBar / LogPanel / TextInputDialog |
| `ui/theme.py`、`ui/theme_manager.py`、`ui/icons.py` | 设计令牌、深浅色主题、窗口图标 |
| `gui_core.py` | **与界面无关**的组合缓存、`__PROGRESS__` 解析、日志分级/失败摘要、`LogWriter`；界面里**禁止**再写一份 |

职责：

- 收集 Token / 仓库 / 输出目录 / 数量上限 / 增量与跳过详情等选项；
- **「同时更新总览库」勾选框**：勾选后 `_resolve_hub_root()` 取**输出目录的上一层**作为
  `--hub-root` 传给 `export()`。父目录已有 `repos.js` / `index.html`、或含其它带
  `data/meta.js` 的兄弟目录时直接采用；否则弹二次确认显示将建在哪，取消则本次不登记
  （勾选状态保留）。枚举父目录失败（只读盘 / 权限受限）按「不像」处理，不让勾选失效。
  该字段随组合保存（`hub`），缺省 `False`；
- 后台线程调用 `export_mod.export(args)`；`_start()` 与 `_check_full()` 在起线程**之前**
  都判同一个 `_busy_kind()`（返回 `""` / `export` / `check`）：按钮在运行期间是禁用的，
  但 `Enter` 走 `QShortcut` 不受按钮禁用态约束，不挡这一道就会并发起两个工作线程
  写同一个输出目录（实测复现过）。判定内部**同时**看标志位（`_exporting` / `_checking`）
  与线程存活：只查 `is_alive()` 会漏掉「线程已退出、终态信号还没被 `_poll` 消费」那个
  轮询周期（80ms），实测该窗口里按 Enter 能顶开第二个导出。忙提示走 `_notify_busy()`，
  且**必须幂等**（`Enter` 的 `QShortcut` `autoRepeat=True`，按住会连发）。
  **标志位一旦置位，所有可能失败的步骤都必须自己回滚**：`Thread.start()` 抛错时要显式把
  `_exporting` / `_checking` 退回 False 并恢复控件（`__DONE__` 永远不会来，标志留成 True
  就再也清不掉）；`_end_export()` / `_end_check()` 必须排在各自终态分支的**第一行**，
  不能放在 `progress.set_*()` 之后。检查侧调 `summarize_failure()` 要传
  `fallback="检查失败，详见日志"`，否则兜底句会漏出「导出失败」。
- 用 `queue` + `QTimer`（80ms）轮询消费日志与 `__PROGRESS__`；`_apply_progress` 把机器行交给
  `gui_core.parse_progress()` 解析成四段信息，`overall` 缺失时退回 `done/total`（兼容旧 exporter）。
  `__FAIL__` 保留进度条当前位置不清零，便于定位卡在哪一步。
- **中断导出（协作式，不是强杀线程）**：
  - 导出核心持有一个模块级 `threading.Event`。界面点「中断导出」只调 `export.request_cancel()`
    置位，`export()` 在**检查点**抛 `ExportCancelled` 主动退出。强杀（Python 没有官方 kill）
    会让 `data/*.js` 写到一半，本项目不做。
  - **取消异常必须继承 `BaseException` 而不是 `Exception`**：`export.py` 里有 25 处
    `except Exception`（图片下载、release compare、PR 详情、分支 diff 全在内），
    继承 `Exception` 会被它们吞成一条 `[warn]` 然后继续跑。`tests/test_export_cancel.py` 守着这条。
  - **在途请求可放弃（`_io_call`）**：`urlopen` 与 `resp.read()` 的阻塞发生在 C 层的 recv 里，
    Python 线程无法从外部打断。Windows 上实测 `shutdown(SHUT_RDWR)` / `close()` / 事后
    `settimeout()` / `SO_LINGER{RST}` / `sock.detach()` **五种手段全部无效**（4 秒仍未返回）；
    唯一有效的 `ctypes closesocket(fd)` 会在 Python 记账之外硬关句柄、fd 回收复用后能误关
    别的连接，**不可用**。因此改成：把整次「连接 + 读完正文」扔进 daemon 子线程，
    主线程 `while not done.wait(CANCEL_SLICE): check_cancel()` 步进等待，命中即抛。
    实测从置位到返回 **30~200ms**（等于 `CANCEL_SLICE`），每次调用额外开销 0.06ms。
    被放弃的子线程最多再活一个 `timeout`（60s）自灭，只把结果放进局部 box、主线程不再读，
    所以**不会写坏文件**（导出全程只有一个写者，落盘永远在主线程）。
    `http_get` / `graphql_post` / `fetch_image_bytes` 三处接入；`HTTPError` 原样抛回，
    上层 `except` 分支无需改动。**新增网络调用必须同样走这一层**。
  - 取舍：放弃的是**客户端等待**，发出去的请求收不回来，GitHub 照样处理、照样扣配额。
  - 三选一终止行：`__DONE__` / `__STOPPED__` / `__FAIL__`。三者恢复**同一组**控件；
    中断走 `__STOPPED__`，不写组合快照、不参与失败摘要、不触发完成提示，提示用 `NoticeBar.warning`。
    工作线程里的 `except ExportCancelled` 必须排在 `except BaseException` **之前**。
  - **静默区**：`cancel_blocked()` 覆盖「写出数据 + `manifest.json` + 总览登记」，期间的中断被
    忽略（否则会留下「部分 js 是新的、部分还是旧的」混合包）。整段只有几秒。
  - **中断按钮等第一条 `__PROGRESS__` 到达才启用**：`export()` 入口会 `reset_cancel()` 清掉
    过期请求，更早点的中断会被静默清掉、按钮却已显示可点（竞态）。
  - 图片下载的 `assets/.index.json` 写入挪进了 `finally`：被中断时也要落盘，
    已下好的图下一轮才能命中复用。
  - 不做断点续传、不做暂停/恢复：重新导出走增量，已下载的资产自然复用。
- **日志分级与完成提示（PR2）**：
  - 日志行由 `gui_core.classify_log_line()` 归成 `error / warn / cache / success / info`，
    `ui.theme.LOG_COLORS` 给出 light/dark 两套颜色，`LogPanel` 逐行上色。**每一行都显式着色
    （含 info）**：`QTextDocument` 里新插入的文本会继承前一个字符的字符格式，只给有色行上色会让
    错误红串到后面所有行；用空格式重置又会变成纯黑、深色主题下看不见。
  - 判定**只看行首语义标记，不做整行关键词匹配**（issue #28）。历史实现末尾有一句
    `if "失败" in text: return LOG_ERROR`，于是统计行（`正文图片: 新下 0, 复用 5, 失败/跳过 0`）、
    以及 commit message / PR 标题 / issue 标题里带「失败」二字的内容全被标红；红不红还取决于上游
    仓库的文案，用户既理解不了也规避不了。
    **同一条纪律适用于所有级别**：`if "已保存" in text` 这类成功判定同样会误伤——进度行的 note 里
    就是 commit 首行，`fix:导出进行时将可选控件冻结 导出完成后恢复` 会被判成成功绿（用户截图
    反馈的第二处）。凡是「正文里出现某词」的规则都不可靠，因为**正文里是上游可控文本**。
    现在的判定顺序（顺序即契约）：
    ① 空行 → info；② **进度行 → info**（见下条）；③ 行首 `_ERROR_PREFIXES`（`[错误]` / `[失败]` /
    `错误：` / `错误:` / `导出失败` / `Traceback (most recent call last)`）→ error；④ traceback 续行
    （`File "` 开头、`XxxError:` 形式）→ error；⑤ `_CACHE_FAIL_RE`（`[缓存] 组合「…」保存失败：`）
    → error；⑥ 行首 `_WARN_PREFIXES`（`[warn]` / `[警告]` / `[rate-limit]`）→ warn；⑦ `[缓存]`
    → cache；⑧ 行首 `_SUCCESS_PREFIXES`（`已保存组合` 等）或 `_RENAME_RE`（`组合「…」已重命名为「`）
    → success；⑨ 其余 info。
    第 ⑥ 条**必须**排在缓存/成功判定之前：`export.py` 有 24 处 `[warn]`，其中 16 处是
    `[warn] … 失败: {e}`，那属于「可继续的降级」，被升级成红字同样是误报。
    `错误:` 用半角冒号的那一条不能省——`export.py` 的参数校验失败走的就是 `log("错误: …")`。
  - **进度行必须最先判、且一律 info**：`progress()` 写出的行是
    `  {阶段} [{done}/{total} {pct:3d}%] · {note}`（`export.py:279`），`note` 里塞着 commit 首行
    （`:1808`）、PR/Issue 标题（`:1852` / `:1969`）、tag / 分支名、文件路径等**上游可控文本**。
    用 `_PROGRESS_RE`（`^[^\[\]]{1,24}\[\d+/\d+\s+\d+%\]`）结构匹配认出来后直接判 info，
    不让任何关键词规则去读 note。进度行的过程性失败（`data/a.md（失败）`）不着色——
    实质信息在紧跟的 `[warn] 读取 … 失败: {e}` 行里（`export.py:2198`）。
  - 组合名（profile name）是**用户可控**的：名叫「失败试验」的组合保存成功时，旧的
    `"失败" in text` 会把它标红；因此缓存写盘失败必须用 `_CACHE_FAIL_RE` 锚定
    `组合「…」保存失败：` 这个位置，不能按子串判。
  - 主题变化（手动切换 + `Theme.AUTO` 跟随系统）都要调 `LogPanel.refresh_colors()` 重刷，
    否则深色底上会留着浅色系颜色。手动切换走 `_toggle_theme`，系统切换走 `qconfig.themeChangedFinished`。
  - `LogPanel._trim()` 截掉头部 1000 行时必须**同步平移 `_spans`**，否则重刷颜色会错位到别的行。
  - `__FAIL__` 时用 `gui_core.summarize_failure()` 从**本轮**日志里挑一句摘要（优先 `[错误]` 行，
    其次任意 error 级行，兜底最后一条），放进状态栏 + 常驻 `NoticeBar.error`（`duration=-1`，
    失败往往要立刻处理）；`__DONE__` 用 `NoticeBar.success`（6s）并附「打开输出目录」按钮。
    `self._run_log` 每轮 `_start()` 重置，避免上一轮的错误被当成本轮原因。
    该函数的 `fallback` 参数默认是导出口径（「导出失败，详见日志」），**检查侧必须显式传
    `fallback="检查失败，详见日志"`**：检查的提示条标题写「检查失败」，正文若说「导出失败」，
    同一张卡片里就自相矛盾了。
- **顶部提示条（`ui/widgets.NoticeBar`）**：全项目只有这一种观感。
  - 入口是 `NoticeBar.success/warning/error/info(标题, 正文, parent=…, duration=…, actions=[(文字, 槽), …])`，
    内部固定 `InfoBarPosition.TOP`（顶部居中、逐条向下堆叠）；`duration=-1` = 常驻到用户手动关掉。
  - **禁止**在 `ui/` 里再直接调 qfluentwidgets 的 `InfoBar.info/success/warning/error`：它用
    `chars = 宽/10` 猜字符数再 `TextWrap.wrap`，中英混排必定低估，长句会折成比窗口还宽的一条
    （`tests/test_notice_bar.py::test_window_only_uses_notice_bar` 守着）。
  - 卡片尺寸**自己算**（`_measure()`：内容自然宽与 `父宽 - 76` 取小，正文按 `QFontMetrics` 逐像素折行），
    随后 `setFixedSize`。因此**位置必须在尺寸变化后重算**：`InfoBarManager.add()` 只在 `show()`
    那一刻定位一次，而卡片要等按钮挂上才知道最终宽度 —— `_apply_shape()` 末尾的 `_reposition()`
    补这一步。删掉它会退回「按 21px 宽度居中、卡片却 594px」的老 bug（913 宽窗口右侧溢出 127px）。
  - 操作按钮必须在 `show()` **之前**建好（`NoticeBar.show` 里先 `addWidget` 再 `show`），否则卡片
    先窄后宽、位置停在旧宽度；`addWidget` 自己托管按钮，不走父类的 `widgetLayout`。
  - 父类 `_adjustText()`（`TextWrap` + `adjustSize`）已被覆盖：空布局的 `sizeHint` 是 21×2，
    放任它会把这套自绘卡片收回去，连不挂按钮的提示都只剩 21px 宽。
- **键盘与无障碍（PR3）**：
  - Tab 顺序在 `ExportPage._setup_tab_order()` 里**显式**设置：Qt 默认按**控件创建顺序**走焦点链，
    而本页面为排版方便先建表单再建底部操作栏，导致 Tab 会先跳到日志框再跳回按钮。
    顺序按「从上到下、从左到右」，并在末尾用 `setTabOrder(order[-1], order[0])` 闭环 ——
    不显式闭环时焦点链会接到内部子部件（实测跳到页面容器 `QWidget`），走一圈后焦点丢失。
  - 焦点链里包含控件内部子部件（如 `PlainTextEdit` 的 `qt_scrollarea_viewport`），
    所以断言/测试只能验「我们关心的控件的相对顺序」，不能断言「下一个就是某某」。
  - 快捷键：`Enter` 触发导出、`Ctrl+Shift+L` 清空日志，都用 `QShortcut` +
    `WidgetWithChildrenShortcut` 绑在窗口上（只在窗口激活时生效，不当全局热键）。
    用 `Ctrl+Shift+L` 而非 `Ctrl+L`：后者在输入框里是「选中行」的常见语义。
  - 日志右键菜单（复制全部 / 另存为文件 / 清空日志）由 `LogPanel` 抛信号
    （`copyRequested` / `saveRequested` / `clearRequested`），控制器接线并负责写盘 ——
    面板本身不碰文件系统，便于单测。
  - 空闲状态两句文案（`ExportPage.IDLE_TEXT` / `IDLE_NO_PROFILE_TEXT`）按「有没有组合」切换；
    删除最后一个组合、清除缓存后也要切回「还没有组合」，否则会显示与实际不符的提示。
  - 布局（操作栏，从左到右）：**按钮 / 按钮 / 进度条 / 百分比 / 总任务进度 / 阶段内计数 / 说明文本**。
    例如 `▓▓▓░░ 47%  9/15  120/540  文件内容 · src/main.py`：
    - **百分比**列：`overall`；
    - **总任务进度**列：已完成阶段数 / 本轮总阶段数。正在执行的阶段算「未完成」，
      故阶段开始时显示 `idx-1/N`、该阶段跑满后显示 `idx/N`；
    - **阶段内计数**列：当前阶段 `done/total`（文件数、图片数、PR 数等）；
    - **说明文本**列：`阶段名 · 当前条目`，无任务时置空。
  - 空闲（未导出）时四段分别显示 `0%` / `0/0` / `0/0` / 空，说明文本不占位；
    每次点「开始导出」都会重置这四段，避免残留上一轮的数值。
  - 两条硬约束（破坏任一条都会让进度条在导出时左右乱跳）：
    1. **进度条与三个计数列都定宽**（见 `ui/theme.py` 的 `BAR_WIDTH` / `PCT_WIDTH` /
       `STAGES_WIDTH` / `COUNT_WIDTH`），**只有最后的说明列吃 stretch**。说明文本长短随进度变化，
       不定宽就会每来一条 `__PROGRESS__` 把进度条挤走。
    2. **说明列必须能被压缩**：它是 `ElidedBodyLabel`（`QSizePolicy(Ignored, Preferred)` +
       `elidedText` 省略号 + 全文进 tooltip）。普通 `BodyLabel` 会把「整段说明要多宽」算进最小宽度 ——
       导出时贴一条长 `Commit diff …`（实测需 549px），页面最小宽度就从 841 涨到 1261，
       窗口比它窄时右侧一截（含组合管理那排按钮）会被窗口直接切掉。换成 `Ignored` 后长文本
       不再参与最小宽度，超宽处画省略号，鼠标悬停看全文。
    3. **列间距统一走 `theme.GAP`**（`ActionBar` / `ProgressPanel` 都用它）；stretch 只给
       `ProgressPanel` 与说明列，别给中间空白列。
  - **排版取向：紧凑、首屏可见、不滚动**。分组用无标题卡片 `SectionCard`（`HeaderCardWidget`
    那 48px 标题栏会白吃一块高度），分组名走表单左侧的标签列。
  - **表单不再套滚动区**：`ExportPage.vBoxLayout` 直接排 [标题行 / 四张卡片 / 操作栏 / 日志 / 状态栏]，
    `SectionCard.bodyLayout` 与 `ExportPage.vBoxLayout` 都开 `QLayout.SizeConstraint.SetMinimumSize`，
    于是页面的 `minimumSizeHint()` = 「内容真正的最小尺寸」，`MainWindow` 用它 + `WINDOW_MIN_WIDTH`
    设最小尺寸（`window.py` **不写死**高度）。这就是「卡片压不扁」的机制：窗口拖到最小尺寸后
    拖不动了，而不是把卡片挤成一条缝。
  - 实测（`QT_QPA_PLATFORM=offscreen` + 注册系统字体后，逐层 `activate()` 再取 `minimumSizeHint()`）：
    页面 913×703，标题栏 32，**窗口最小尺寸 913×735**（此前写死 880×620 —— 620 往上到 735 那
    115px 正是卡片会被压扁的区间）。改前整张表单的自然高度是 446px，而窗口最小高度只有 620，比
    「446 + 操作栏 + 日志最小值 + 状态栏 + 边距」还矮，所以一旦缩到最小、滚动区又在，内容就
    从底部被截掉一部分（靠滚动才能看见）。
    宽度 913 由「数量上限」那一行决定（4 组「标签 + 数字框」，间距 18），比 `WINDOW_MIN_WIDTH`
    的下限 880 宽；把数字框收窄到能裁掉 5 位数的宽度就能回到 841，但那属于用不可读换紧凑，不做。
    各区块最小高度：标题行 30 / 组合 80 / 导出参数 169 / 数量上限 81 / 选项 46 / 操作栏 32 /
    日志卡 154（用户拉高时最多长到 324）/ 状态栏 19，加上 `PAGE_MARGIN`、7 个 10px 间距与标题栏。
    「选项」行现有 5 个勾选框（含「同时更新总览库」），行内间距取 `theme.OPTIONS_ROW_SPACING = 12`：
    实测最窄（913）下行可用 833px，5 个共需 541px + 4×12 间距 = 589px，**剩余 244px**，
    每个勾选框实得 141px（最宽的那个需 128px）。加挂前是 4 个、间距 18px；改为 5 个后
    最小高度**不变**（常规 735 / 紧凑 637），所以这条不构成新的高度压力。
    注意 offscreen 平台默认没有字体目录、中文会退化成方块，量出来的宽度偏小（曾因此得到
    「930×712」这个偏窄的数）；数值以注册字体后的这一组为准。
  - 量最小尺寸必须走 `ExportPage.contentMinimumSize()`，**不能直接读 `window.minimumSizeHint()`**：
    Qt 的布局尺寸是延迟重算的，改完内边距后父布局拿到的仍是子控件上一轮的
    `minimumSizeHint`；而窗口那一层还要经过 `QStackedWidget`，它同样有自己的缓存。
    该方法的做法是自底向上逐层 `invalidate()` + `activate()`，再取页面 hint，加上标题栏高度。
    踩过的坑：只 invalidate 页面 → 紧凑档高度纹丝不动、切回来也回不去；再 `adjustSize()` →
    仍是上一档；`processEvents()` 能对，但那要起事件循环，构造函数里不能用。
  - 日志卡的取舍：它是唯一「越大越有用」的区域，故 `addWidget(card, 1)` 吃剩余高度；但卡片本身
    `setMaximumHeight(LOG_MAX_HEIGHT + 上下内边距)` 封顶，最大化到 4K 时不会变成一张大半空白的卡片。
  - 极小屏靠 `ExportPage.setCompact(True)` 收紧 `CARD_PADDING` / `CARD_SPACING` / `ROW_SPACING`
    与日志下限（`COMPACT_*` 令牌），**不动字号与控件定宽** —— 那两样一改就会换行、反而更高。
    实测最小高度 703 → **605**（省 98px），`setCompact(False)` 能完整回到 703（不会残留半档）。
    窗口最小高度相应 735 → **637**。
- **显示缩放（高 DPI）**：
  - `app_gui.py` 在**构造 `QApplication` 之前**调用
    `QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.RoundPreferFloor)`。
    Windows 上非整倍缩放（笔记本常见的 125% / 150%）原来按 PassThrough 渲染，界面等比放大
    25% / 50%，940×860 的设计尺寸在 1080p 上几乎顶满屏；取整后 125%/150% 归到 100%、
    175% 归到 200%，200% 的 4K 屏本来就是整倍、不受影响。
  - **代价**：125%/150% 屏上本应用比系统其它应用小一号。用户明确不要可切换开关，
    所以这不在界面上暴露；要改只能改代码。
  - **运行时改不了**：换显示器缩放设置后必须重启，提示语里也没提（无开关可提示）。
  - 不做：`AA_EnableHighDpiScaling`（Qt6 里已是 no-op，加了只会误导）、`build_exe.py` 里塞
    DPI manifest（Qt 自带 manifest 已声明 per-monitor v2）、自绘缩放。
  - 窗口尺寸由 `MainWindow._fit_to_screen()` 按 `screen().availableGeometry()` 夹取：
    大屏保持 `DESIGN_SIZE`（940×860）不铺满，小屏取可用区域的 92%，
    且 **最小尺寸优先于屏幕**（`max(min_h, ...)` 外层）—— 屏幕真装不下时宁可略出屏，
    也不把卡片压扁。可用高度装不下内容最小高度时先切紧凑档再夹取（顺序不能反）。
    窗口位置水平居中、垂直 1/4 偏上；坐标再夹一次到可用区域左上角，
    避免窗口比屏幕大时标题栏被推到屏外、拖不回来（实测 offscreen 下窗口能跑到 x=-266）。
- 参数以**组合（profile）**为单位持久化到 `gh_token_cache.json`：一个组合 = 仓库 + 输出目录 + Token + 数量上限 + 各选项开关；UI 下拉整体切换（`_apply_profile` 组合→控件），点「保存」/导出成功后写回（`_capture_profile` 控件→组合）。Token 为单行输入框，默认掩码显示，「显示明文」切换明文；真值存于 `_token_plain`，`_resolve_token` 负责把掩码还原成真值。
  - **缓存文件位置**：`gui_core.data_dir()` 决定，**exe 同目录优先，不可写时回落 `%LOCALAPPDATA%\Mirror_export\`**。可写性靠真的写一个探针文件判断（`_dir_writable()`），不能用 `os.access`——Windows 上它对目录的判断受只读属性 / 继承 ACL / UAC 虚拟化影响。注意与 `exe_dir()` 的分界：**产物（默认输出目录、日志另存位置）跟着 exe 走是对的，配置不该**。
  - 缓存结构 v3：`{"version":3, "profiles":[{name, repo, out, token_enc, max_*, skip_details, include_contents, force, incremental, last_used}], "active": "<组合名>"}`，最多 20 个组合。
  - **Token 在磁盘上是密文**（`token_enc`，`dpapi:` 前缀，Windows DPAPI 绑定当前用户账户）。内存里全程明文：`load_cache` 解密、`save_cache` 加密只在读写边界发生，业务代码拿到的 `profile["token"]` 语义不变。v2 的明文 `token` 读出来直接用并顺手加密写回（一次性迁移）。解密失败（换机器/换用户）只把该组合 Token 置空并标 `token_needs_refill`（纯内存标记，不落盘），`repo`/`out`/上限/选项全部照常可用——**不能抛异常**，否则 `load_cache` 的 `except` 会把整份缓存隔离成 `.bad`。非 Windows 平台如实写明文 `token`，不假装加密过。
  - `load_cache()` 兼容 v1（`{"tokens":[...], "last_repo", "last_out"}`），检测到旧结构时调用 `gui_core.migrate_v1` 转成组合并立即写回，旧数据不删除。
  - 组合的增删改查为 `list_profiles` / `get_profile` / `upsert_profile` / `delete_profile` / `rename_profile` / `active_profile`。
  - `gui_core.migrate_v1` 的要点：用**已生成条数**（`first = not profiles`）而非原始下标判断「首条」，因为 `tokens` 前几项可能因非 dict / 空 token 被 `continue` 跳过；v1 若已含 `max_*` / `skip_details` / `include_contents` / `force` 等字段则一并继承，不退回默认值；重名用 `名称 (2)`、`名称 (3)` 递增去重。
  - `active_profile()` 在 `active` 失效时按 `last_used` 回落到最近使用的一条；`delete_profile` 删掉当前 active 时把 `active` 置空，正是交给这条回落逻辑。
  - 控件 ↔ 组合的字段搬运只在两处：`_apply_profile`（组合→控件）与 `_capture_profile`（控件→组合），避免字段逻辑散落。`_collect_args()` 仍直接从控件取值，因此**导出核心零影响**。
  - Token 为单行 `LineEdit`（不是下拉框）：真值存于 `_token_plain`，输入框按「显示明文」显示明文或 `mask_token()` 结果；`_resolve_token` 在「输入框内容 == mask_token(_token_plain)」时返回真值（用户没动过），否则以输入框内容为准（用户改了）。`_profile_for_save` 在解析结果为空时保留该组合已存的 Token，避免掩码状态下误清空。
  - `_set_token_field()` 是写 Token 控件的唯一入口（切组合、取环境变量兜底都走它）。
  - 导出期间 `_set_profile_btns_state(False)` 会锁定**组合区与全部导出参数控件**：组合下拉、四个组合按钮、「清除缓存」，以及 `self.param_widgets` 里登记的仓库 / 输出目录 / 浏览… / Token / 显示明文 / 记住到本机缓存 / 四个数量上限 / 五个选项开关（含「同时更新总览库」）。`_poll` 在 `__DONE__` / `__FAIL__` 两个分支都恢复可用。
    - 原因：工作线程在启动时拍下快照、结束后把快照写回磁盘，导出中任何被改动的控件都会在写回时被**静默吞掉**（界面显示新值、缓存里仍是旧值），所以必须锁住全部参数控件，而不只是按钮。
    - 注意：Fluent 控件的 `setEnabled(False)` 自带可见的禁用外观（不必像 ttk 那样补 `style.map`），但仍然要确认新增控件的禁用态**看得出差别**——本项目曾因按钮被禁用却和可点状态长得一样，让用户以为「导出中按钮还能用」。新增控件若要参与导出锁定，记得 `self.param_widgets.append(w)`。
  - `save_cache()` 用「临时文件 + `os.replace`」原子写出，**返回 bool 表示是否真的写成功**；失败时清理 `.tmp` 残留。调用方（`upsert_profile` 等）必须检查返回值：写盘失败（Program Files / 只读 U 盘 / 磁盘满 / 被杀软锁）要抛出或明确提示，**不得**继续打印「已保存」的假成功日志。
  - `load_cache()` 遇 JSON 损坏时把原文件改名为 `<名>.json.bad` 备份后再从空缓存开始，避免后续写回直接覆盖掉可恢复的内容。因为这条隔离是**整份文件**级别的，`gui_core.normalize_profile` 必须对每个字段做类型防御（含 `name` 用 `str()` 兜底），否则一条脏数据就会让用户看到「0 个组合」且不知原因。
  - 「清除缓存」会删除缓存文件并调 `_apply_profile(dict(DEFAULT_PROFILE, name=""))` 让**全部控件真正归位**（仓库 / 输出目录 / Token / 数量上限 / 选项），与提示语承诺的范围保持一致。
  - 工作线程的异常处理用 `except BaseException`：`export()` 参数校验失败走 `sys.exit()` 抛 `SystemExit`（`BaseException` 子类），只 `except Exception` 会漏接，导致 `__DONE__` / `__FAIL__` 都不入队、界面永久卡在「导出中…」。`finally` 里还有一次「未发终止信号则补发 `__FAIL__`」的兜底。

注意：Token 缓存只在外网导出机本地，**不会**写入导出包。

### 4.3 `viewer/`（内网查看器）

- `index.html` 固定按序加载 9 个 `data/*.js`，再加载 `js/app.js`；
- `app.js` 从 `window.GH_DATA` 读数据，用内存 `state` 切换视图（无 hash 路由）；
- 换页（侧栏 / 列表进详情 / 站内引用互跳）会把当前视图快照压入 `navHistory`；详情页顶部「← 返回」弹栈回到上一浏览页，栈空则清 detail 回当前列表；
- 搜索、PR/Issue 过滤、Commit 页 ref 切换、文件树点选、compare 运行只重绘，不入导航历史；
- 视图：`overview` / `prs` / `issues` / `commits` / `tags` / `branches` / `compare` / `files` / `readme`；
- **提交总池**：`commitPool()` 把 主干（`commits.js`）→ graph 节点 → PR 内 commit（`prs[].commits_list`）→ Release compare 四者按 sha 去重合并（先命中者字段更全）。`findCommitAnywhere()` 查该池并容忍短 sha。Commit 详情、分支详情、正文 commit 链接全部走它，因此**分支独有提交与未合并 PR 的提交都能点开**（旧版只查 `commits.js`，点进去显示「未找到」）；
- **Commit 页按 ref 查看**：`commitRefs()` 由 `graph.refs` 生成选项（默认分支排最前，标签按「指向提交的时间」新→旧排，时间未知的排最后）；`commitsForRef()` 从该 ref 的 tip 沿 `parents` 回溯得到可达提交（GitHub reachable 语义，带环状保护）。默认分支直接沿用 `commits.js` 顺序以保持旧观感；旧导出包无 `graph.js` 时不显示选择器，退回原来的平铺列表；
  - **条数档位与「加载更多」**：与分支树同一套模式——顶部档位选择（`150 / 300 / 600 / 全部`，默认 150）、底部「加载更多（还有 N 条）」每次 +150，均属**同页显示控制、不入 `navHistory`**；`state.commitLimit` / `state.commitRows` 纳入 `snapshot`/`restore`。切换 ref 时把 `commitRows` 重置回档位值（换 ref 相当于换一批提交）。
  - **搜索时不截断**：`state.search` 非空时跨全量匹配并显示全部命中（否则要翻很多页才找得到），此时隐藏档位选择与加载更多，计数文案改为「匹配 N 条（跨全部 M 条）」。
  - Commit 列表行带 `.commit-row` 类，挂 `content-visibility: auto` + `contain-intrinsic-size`（理由同分支树：长列表瓶颈在 DOM）；
- **分支页 Git Graph**：`js/gitgraph.js` 是纯函数模块（无 DOM 依赖，可在 Node 单测），负责拓扑排序与泳道分配；`app.js` 的 `renderGitGraph()` 只做 DOM 拼接。
  - `topoOrder()`：Kahn 排序保证「子提交在父提交之前」，同级按 `author_date` 新→旧（`sha` 兜底稳定）；环或异常输入按日期补齐，**不死循环、不丢节点**；
  - `buildRows()`：逐行分配泳道。**泳道会回收复用**——合并提交把分支收回时，紧接着的新分支优先复用刚腾出的泳道，因此「从主干拉出 → 合并回主干」这种最常见的 PR 模式**只占 1 条泳道宽度**，不会每合并一次就右扩一格（早期版本因排除「刚腾出的泳道」导致该问题）。合并提交的多个父各占一条泳道；尾部空闲泳道即时裁剪；所有行的 `laneCount` 统一为全局最大值，保证左侧留白一致。
    - `opts.maxRows`：**不传 = 默认 150**；显式传 `0` 或负数 = **不限**（用于「显示全部」与首屏探测全局泳道数）。超过上限时截断并置 `truncated`。
    - `opts.laneCount`：**强制统一的泳道列数**，用于「加载更多」时保持左侧宽度不变（见下条）。
    - 泳道数超过 `maxLanes`（默认 8）只置 `overflow` 提示**横向滚动**，不截断数据。
      判定必须用**整行泳道数** `laneCount`（`laneCount > maxLanes`），**不能只看本行提交所在的 `lane`**：
      某行同时活跃的泳道可能比提交自身更靠右，只看 `lane` 会漏报「可横向滚动」提示；
  - **配色语义**（重要，改之前先读懂）：颜色跟着「分支线」走，**不跟泳道号**——同一泳道上下两行可能承载两条不同分支（上面收进来、下面放出去）。色号在**分支头（`graph.refs` 指向的提交）处切换**：一条线属于哪个分支，取决于它向下走时最近经过的分支头。于是「`next` 领先 `main` 且未合并」时，`next` 的独有提交是 next 的颜色，跨过 `main` 的 tip 后才变回主干色；而被合并回主干的 PR 分支始终保留自己的颜色。色号 **0 固定留给默认分支**，其余分支在 1..7 循环，避免与主干撞色；
  - `cellSvg()`：输出单行 SVG，观感对齐 VSCode Git Graph——同泳道走直线、跨泳道走**三次贝塞尔曲线**；曲线在「圆点端」用水平切线、在「泳道端」用垂直切线，两段在圆点处自然接成**圆角肘**（控制点系数 `TANGENT_K = 0.5523`，即四分之一圆的三次贝塞尔逼近值；配合 `LANE_W≈ROW_H/2` 让水平跨距≈垂直跨距，曲线才够圆，跨距比越大越像折线）；线段与圆点按各自分支线着色（css 用 `.gg-c0..7` 的 `--gg-c` / `--gg-bg` 统一驱动连线、圆点、标签三者）；**合并提交**（有效父提交 ≥2）画更大的空心圆，普通提交画实心圆；`stub` 节点画空心虚线圆点，表示「历史未导出」；坐标统一收敛到 1 位小数；
  - 行内为**单行紧凑布局**：`泳道 SVG | 引用标签 | 提交说明 | 短 sha · 作者 · 日期`；分支标签跟随其分支线配色（默认分支额外加绿环），标签用紫色+菱形标记区分。行高 `ROW_H`（26px）必须与 css `.gitgraph-row` 的 `height` 严格相等，且**分隔线必须用 `box-shadow` 而不是 `border`**：`border` 会占掉 1px 内容高度，使相邻行的 SVG 之间出现 1px 缝隙，竖线被逐行截断、看起来像虚线；
  - **条数控制与「加载更多」**：面板顶部有档位选择（`150 / 300 / 600 / 全部`，默认 150），底部有「加载更多（还有 N 条）」按钮，每次追加 150 条。两者都只改 `state.graphLimit` / `state.graphRows` 后 `render()`，属**同页显示控制，不入 `navHistory`**。
    - **前缀稳定性**（实测保证）：`maxRows=N` 的 `cells` 与「全量布局取前 N 行」逐行完全一致（sha / lane / color / segments 全等），所以追加时已显示的行不会重排，「加载更多」只做追加是安全的。
    - **宽度漂移及其消除**：`maxLane` 会随渲染行数增长（并行分支只有在渲染到相应位置时才出现）。若直接用局部布局的宽度，追加后 `maxLane` 变大、**已显示的行会整体右移**。因此 `renderGitGraph()` **先做一趟全量布局**只为取 `probe.laneCount`，第二趟按当前条数渲染并传入 `laneCount: probe.laneCount` 强制同一宽度。实测 3000 节点全量布局仅约 2ms，可忽略。
  - **大列表渲染开销**：瓶颈在 DOM 而非布局（实测 3000 行：布局 ~2ms，占 96% 的时间花在 DOM 解析与回流，约 27k 节点 / 65ms）。因此 `.gitgraph-row` 加 `content-visibility: auto` 跳过视口外行的渲染（**必须同时给 `contain-intrinsic-size: auto 26px`**，否则浏览器不知道离屏行高、滚动条会乱跳）。不支持的浏览器自动忽略，不影响功能；
  - 布局抛异常时只降级为一条提示，不拖垮整页；无 `graph.js` 的旧包不渲染图，仅显示分支表。
- 项目概览含 GitHub 风格贡献墙：按日统计 Commit（`author_date`）、PR/Issue（`created_at`）、Release（`published_at`）、Tag（前端用同名 Release 日期或对应 commit 日期推断；无法定位则不进墙）。热力图横滑全历史，默认停在最右；色阶按当日总贡献的四分位（少量非零天时用固定阈值）。墙下汇总行可选 1 天 / 7 天 / 30 天 / 90 天 / 365 天 / 从最初 / 自定义天数，只影响汇总数字，不缩放热力图；变更后将墙滚回最右；
- 详情页支持：PR 文件 diff、Issue 评论、Commit message 与文件、Release compare 摘要、文件树与已缓存文本源码；
- **版本对比页**：base / head 都可选**分支或标签**（`compareRefs()` 有 `graph.refs` 时复用 `commitRefs()`，旧包退化为纯 tag 列表）。默认 `base` = 默认分支、`head` = 最新 tag（无 tag 则取第一个非默认分支）。
  - **算法用「可达集合差」而非数组下标切片**：`reachableSet(ref)` 沿 `parents` 回溯得到该 ref 的可达提交集合，`compareResult()` 取 `headSet \ baseSet` 为 head 领先的提交、`baseSet \ headSet` 为落后条数。旧实现用 `commits.js` 的数组下标切片，**对分支根本不成立**（分支独有提交不在 `commits.js` 里，切片只能在主干上近似）；现在经 `commitPool()` 取提交，分支独有提交也能正确对比。
  - **分叉点**：取「两端都可达的提交里日期最新的那个」近似 merge base；历史被截断时可能找不到，此时显示提示。注意 tag 可能指向**未导出的 stub 提交**（如指向更早的、未在镜像内的 tag），这种情况可达集合只有该 stub 自己，故会显示「领先 0 / 落后 N / 未找到共同祖先」——这是事实正确的表现。
  - **文件差异只在有预计算时显示**（内网无法现算任意两 ref 的 diff）：`precomputedFiles()` 只认「方向完全一致」的缓存——`branches[].compare`（`base` 为默认分支、`name` 为该分支，即分支详情页用的那份）与 `releases[].compare`（`base` 为上一 tag）。**方向相反时故意不展示**，因为增删会对调、直接展示会误导。比对 ref 时**必须同时比 type**（用 `refKey`，`branch:main` ≠ `tag:main`）：仓库里可能同名分支与标签，只比 `name` 会把「默认分支→某分支」的差异当成「同名 tag→某分支」展示。相关文案 `--skip-details` 时说明未缓存。
  - 结果列表复用「档位 + 加载更多」共用模式（`state.compareLimit` / `state.compareRows`，纳入 `snapshot`/`restore`）；切换对比目标时把 `compareRows` 重置回档位值。结果为空且 base 有独有提交时，提示可对调 base / head 再看；
- 正文中的 `#123` 与同仓库 GitHub 链接会被改写为站内跳转；`/commit/<sha>` 链接是否改写取决于该 sha 是否在提交总池中（不再只认主干）。

## 5. data/*.js 数据格式

统一形式：

```js
window.GH_DATA=window.GH_DATA||{};window.GH_DATA.<name>=<compact-json>;
```

| 文件 | 顶层类型 | 核心字段 |
|------|----------|----------|
| `meta.js` | object | `repo`、`default_branch`、`exported_at`、`incremental`、`limits`、`options`、`file_stats`、`image_map`、`paginate_truncated`、`paginate_capped` |
| `prs.js` | array | `number`、`title`、`state`、`merged`、`comments`、`files[]`、`issue_comments[]`、`commits_list[]`、`pr_comments_fetched`、`pr_commits_fetched`、`files_truncated`、`commits_truncated`、`comments_truncated` |
| `issues.js` | array | `number`、`title`、`state`、`issue_comments[]`、`closed_by_pr`、`comments_truncated` |
| `commits.js` | array | `sha`、`message`、`files[]`（**可选**：键存在 = 已确认结果，键不存在 = 没抓过）、`stats`、`has_diff`、`parents[]` |
| `tags.js` | array | `name`、`sha` |
| `releases.js` | array | `tag_name`、`body`、`compare`、`related_prs[]` |
| `files.js` | object | `tree[]`（path/type/size/sha）、`contents{path→text}`、`truncated` |
| `branches.js` | array | `name`、`sha`、`protected`、`default`、`default_branch`、`head{message,author_name,author_date}`、`compare{base,base_sha,total_commits,ahead_by,behind_by,status,merge_base,commits[],files[],truncated,api_truncated[,behind_approx]}` |
| `graph.js` | object | `default_branch`、`refs{branches{name→sha},tags{name→sha}}`、`nodes[]{sha,message,author_name,author_date,author,parents[],files[]?,stats?{},has_diff?,stub?}`、`truncated` |

`files.contents` 中的路径与 `tree` 一致；图片正文不进 contents，而落到 `assets/<path>`，由查看器按相对路径引用。

`meta.image_map` 为 `{ 原始URL: "相对 assets 的路径" }`，例如：

```json
{
  "https://github.com/user-attachments/assets/xxxx": "externals/ab12cd34ef56.png",
  "https://raw.githubusercontent.com/owner/name/main/docs/a.png": "docs/a.png"
}
```

查看器 `mdSrc()` / HTML `<img>` 在渲染时优先查该表，命中则输出 `assets/<mapped>`；未命中的 `http(s)` 外链仍原样保留（外网可显示，内网走 `onerror` 标记为损坏）。

## 6. 增量导出机制

默认开启（GUI 勾选 / CLI 不传 `--full`）。

| 数据 | 命中条件 | 行为 |
|------|----------|------|
| Commit 列表 | sha | 本轮窗口外的历史 commit 全部保留（无限累积） |
| Commit diff | `has_diff` 或 `files` 非空 | 不重复拉 `/commits/{sha}`；**失败/超预算的条目不带 `files` 键**，下轮会重试；**窗口外仍缺 diff 的历史条目也参与本轮预算**（窗口优先，历史按新→旧取剩余额度） |
| PR 详情 | `updated_at` 相同、`pr_files_done()`（`files_fetched`，旧包退化为 `files` 非空）**且** `pr_commits_done()`（`pr_commits_fetched`，旧包退化为 `commits_list` 非空）**且** `pr_comments_fetched`（或 `issue_comments` 非空） | 整条复用；失败产生的空 `files` / 空 `commits_list` 不再被当成已完成 |
| Issue 详情 | `updated_at` 相同且 `comments_fetched`（旧包退化为 `issue_comments` 非空） | 整条复用 |
| PR 评论 | `updated_at` 相同且 `pr_comments_fetched`（或 `issue_comments` 非空） | 与 PR 详情同一判断，见下表「两个键不能合并」 |
| Issue closed_by | 缓存中已有 `closed_by_pr` 字段（含 null） | 不再查 timeline |
| 文件正文 | path 的 blob sha 未变 | 复用 `contents` |
| 图片（树内） | `assets/.index.json` 中 path/sha 一致且文件存在 | 跳过下载 |
| 正文外链图片 | `.index.json` 中 `ext:<url>` 对应文件存在 | 跳过下载，仍写入 `image_map` |
| Release compare | `published_at` 未变、已有 `compare`，且 `head_sha` 判据两边信息量对等（见下） | 整块复用 |
| Release 关联 PR | `body` 每轮重新解析（与 compare 是否命中缓存无关） | `related_pr_nums` → 回填 `related_prs`；命中缓存时也不得缺失 |
| 分支条目 | `sha` 未变、已有 `compare` 与 `head`、且 `default_branch` 未变 | 整条复用（0 次 API） |
| 分支列表 | 本轮 `/branches` 请求失败 | **沿用上一轮快照**并在 `meta.file_stats.branches_stale` 标注，不清空 |
| 分支 commit diff | graph 节点 sha 命中且上轮已有 `files`/`has_diff` | 整块复用（0 次 API，不占预算） |

> **「失败 ≠ 空结果」原则**：增量缓存必须区分「上轮真的抓到了（哪怕结果是空）」与
> 「上轮抓取失败 / 超出预算」。后者若被写成确定的空结果，就会把一次网络抖动或一次
> `--skip-details` 永久固化成「已完成」。
> 因此 commit diff 用「`files` 键是否存在」、PR/Issue 用显式 `files_fetched` /
> `comments_fetched` 标记来表达「已确认」，失败条目一律不带这些成功标记。
>
> **Release compare 的 head_sha 判据（`release_compare_reuse_ok()`）**：比较的是
> 「上轮记录的 `compare.head_sha`」与「本轮 tag 指向的 sha」，但两边信息量常常不对等
> ——`--max-tags` 窗口外的 release 本轮根本不去解析 tag，拿不到 `cur_head_sha`。
> 口径：① 本轮无 sha（窗口外）→ **允许复用**（否则窗口外的 release 每轮都重拉一次
> compare，纯浪费配额）；② 本轮有 sha、上轮没有 → 重拉一次补齐；③ 两边都有 → 必须相等。
> 旧实现在 ① 上判成不匹配，等于把「不知道」说成「变了」。
>
> **窗口外的历史条目不再漏补**：待补清单 = 本轮窗口内缺 diff 的 + 缓存里仍缺 diff
> 的历史条目，按「窗口（新→旧）优先，历史（新→旧）拿剩余」分配预算，全部经
> `export.plan_commit_diffs()` 一次算清（串行，不在并发里自增）。所以调大
> `--max-commit-diffs` 现在真的能补回之前失败/超预算的缓存条目；更老的、从未导出过的
> 提交仍要等 `--max-commits` 把它带进窗口。
>
> **两个评论标记键不能合并**（这一条是踩出来的，改之前务必读完）：
>
> | 键 | 用在 | 为什么 |
> |---|---|---|
> | `comments_fetched` | Issue | `/issues` 列表项**带** `comments` 字段，「上游说 0 条」是可靠信息 |
> | `pr_comments_fetched` | PR | `/pulls` 列表项**没有** `comments` 字段（只有 `comments_url` 等 URL 字段） |
>
> 旧实现是 `if (pr.get("comments") or 0) > 0:` —— 在 `/pulls` 列表下**恒假**，
> 走 else 写死 `comments_fetched = True`。实测某机 99 个 PR 里 93 个是这种**假 true**，
> 一条对话评论都没抓过，却因为标记"已确认"而永远复用、永远暴露不出来。
> 键名相同就救不了（复用命中即跳过），所以 PR 侧换新键；旧包等价于「从未标记」，
> 升级后第一轮必然重抓一次，此后收敛。
>
> **判据只有一份实现**：`export.comment_reuse_ok(kind, old)` /
> `pr_reuse_ok` / `issue_reuse_ok`。它曾经内联在 `export()` 的循环体里，
> 想测就得跑整轮联网导出，于是长期零测试覆盖——那正是上述缺陷能潜伏数月的直接原因。
> 新增可复用字段时，请沿用这个形状：**纯函数 + 单测**，不要写回循环体。
>
> **PR 详情的三处分页各自留痕**：`/pulls/{n}/files`、`/issues/{n}/comments`、
> `/pulls/{n}/commits` 都走 `paginate()`，各自可能撞上 `--max-*` 上限。三者
> **必须各自判、各自写**，不许一项有缺就把另两项的正向结论也拉成「不完整」：
>
> | 字段 | 由谁写 | 查看器怎么用 |
> |---|---|---|
> | `files_truncated` | `pr_truncation_flags()` | `N+ 文件`（`+` = 至少这么多） |
> | `commits_truncated` | 同上 | `N+ 个提交` |
> | `comments_truncated` | 同上 | 评论数后缀 |
>
> `comments` 的条数**只在未截断时**才用 `len(comments)` 回写（`pr_comments_fetched and
> not entry["comments_truncated"]`），否则列表项自带的 `comments` 计数会被截断后的
> 条数覆盖成偏小值。判据只看 `Paginated.truncated`，不看 `len(items) >= max_items`
> ——后者在「上游正好这么多条」时会假阳性。
>
> **Issue 侧的两手都看**：`issues.js` 的 `comments_truncated` 由
> `issue_comments_truncated()` 算 = 分页标记（`Paginated.truncated`，撞 200 上限）+
> 上游给的评论总数（`item.comments` > 本地抓到的条数）；PR 侧只看分页标记——
> `/pulls/{n}/comments` 没有可靠的计数可比。
>
> **`paginate_skipping()` 的 `truncated` 同样按事实判定**：页内有被 `skip()`
> 丢弃的 PR 时，该页占名额，不能用「本页不满 100」推出过滤后已到底；记录
> `skipped_here`，只有无过滤且自然到底才算未截断。
>
> **`paginate()` 的 `truncated` 按事实判定**：循环里用 `ended_naturally` 记录「是因为
> 没有更多数据才退出」（空批 / 非 list / 本页不满 100 条 / 撞到 10000 条保护上限），
> 只有「凑够 `max_items` 被迫停下」才算截断；满页退出时信息不足，保守标截断。
> `capped` 单独表示「撞到 10000 条保护上限」，与 `--max-*` 无关（无限模式下也会发生），
> 与 `paginate_truncated` 一起登记进 `meta`——以前只打一行 `[warn]`，事后无法判断
> 这个包是否被硬截断过。
>
> **不再接受「上游计数为 0」作为免标记理由**：那会让老包里的无评论条目永远
> 命中复用捷径、永远补不上标记，与全量检查形成死循环（检查侧认标记，导出侧不写）。
> 现在这类条目会重拉一次评论，抓到空结果同样写标记，一轮收敛。
>
> **跨轮派生字段不得依赖缓存命中分支**：像 `related_pr_nums` 这种「只由本轮已拿到的
> 数据派生」的字段，必须在复用判断**之前**无条件计算。否则命中缓存时会缺失该字段，
> 后续回填段（`related_prs`）会把它覆盖成空值，造成静默丢数据。
>
> **`meta.image_map` 跨轮合并**：正文图片映射每轮与上一轮**合并**（新结果优先），
> 并剔除目标文件已不存在的悬空项。这样第二轮带 `--no-assets`、或本轮收集到的 URL
> 集合为空时，`assets/externals` 里已下载的图片仍能被查看器正确引用，不会整块清空
> 导致正文图全部裂图。`--full` 全量导出不继承旧映射。

设计意图：多轮导出越跑越快，且旧 commit/diff 不被本轮窗口裁掉。改缓存键或结构时，必须保证旧包仍能被 `parse_data_js` 读回。

## 7. 安全与体积边界

1. **Token**：只在外网进程内使用；导出包与 `data/*` 不含认证信息。
2. **XSS**：viewer 渲染外部 HTML 前必须 `esc()` 或 `processRichHtml()`；`js_assign` 对 `</` 做转义。
   - **正文原始 HTML 走白名单净化**：`mdToHtml()` 提取出的原始 HTML 块先经 `sanitizeHtml()`
     （`viewer/js/app.js` 顶部）—— 只保留 `SAFE_TAGS` 内的排版标签与 `SAFE_ATTRS` 内的属性，
     丢弃全部 `on*` 事件属性、`style` 属性，以及 `javascript:` / `vbscript:` / `data:` /
     `blob:` / `file:` 协议（含用空白/控制字符混淆的写法）。
     `SAFE_ATTRS` **不含 `id` / `name`**：正文节点不得冒用页面自身控件的标识（DOM clobbering）。
     查看器自己的 16 个 id 都写在 `app.js` 的模板字符串里直接拼、不经本白名单，故不受影响；
     代价是正文里手写的 `<a name="x">` 锚点失效（GitHub 正文的页内跳转用 `#user-content-*`，
     本查看器本来就不生成这类锚点）。
   - 新增可渲染标签或属性时必须同步加进这两个白名单；**禁止**退回「黑名单只删
     script/iframe」的实现（旧实现正是这样漏掉了 `onclick` / `ontoggle` / `svg onload`）。
   - **markdown 链接同样要过协议白名单**：`mdInline()` 里的 markdown 链接 / autolink / 裸 URL
     三条路径统一走 `mdLink()`（`viewer/js/app.js`，唯一出口），由它调用 `safeUrl()` 判定；
     不合法时**不生成链接**、只留已转义文本（留一个 `href` 为空的 `<a>` 会让右键菜单多出
     「在新标签打开」的无效项）。`esc()` 只转义 `& < > "`，挡不住协议，**不能**当作这里的守卫。
   - 因此 XSS 出口共有**三处**：正文原始 HTML（`sanitizeHtml`）、markdown 链接（`mdLink`）、
     `window.open`（如右键「打开原图」，只放行 http(s)/file）。三处都必须校验协议。
   - **标签颜色必须校验格式**：`labelHtml()` 把 label 的 `color` 拼进 `style` 属性，这条路径
     **不经** `sanitizeHtml()`，故颜色值只认 `^[0-9a-fA-F]{6}$`，不合法回落 `6e7681`。
3. **体积**：
   - 默认 GUI：80 PR / 80 Issue / 100 commits/轮 / 50 tags；
   - 单文件 >400KB 不缓存正文；
   - 二进制扩展名（`BINARY_EXT`）不缓存正文；
   - 单文件 patch 超过 80000 字符会截断；
   - 图片单文件 >2MB 不下载（树内图与正文外链图共用上限 `BODY_IMAGE_MAX_BYTES`）；
   - Token 只发给 GitHub 系域名（`github.com` / `*.githubusercontent.com` / `githubassets.com`），不发给第三方 CDN；
   - 含 `jwt=` 的签名 CDN URL 不附带 Token（避免干扰）；
   - 正文附件需 Token 具备读取 Issues/PR 的权限（fine-grained：Issues + Pull requests → Read）。
4. **速率**：`X-RateLimit-Remaining == 0`（该值会抖，不做精确判断）或 HTTP 403/429 时自动等待，单次 ≤90s 且并发时整个池子一起停；5xx 指数退避重试。

## 8. 打包与运行

- 源码运行：`python app_gui.py`（界面需 `PyQt6` + `PyQt6-Fluent-Widgets`，导出核心仍只要标准库）或 `python export.py ...`；
- **版本号查询**：`python export.py --version` 与 `Mirror_export.exe --version` 都打印
  `export.VERSION`。GUI 侧必须在构造 `QApplication` **之前**短路 `--version`，否则从命令行
  问版本会先弹出一个窗口、还得手动关掉；`--windowed` 打包后无控制台，`print` 无处可去时
  退化为信息框。
- 打包 exe：PyInstaller 打包 `app_gui.py`，并把 `viewer/`、`export.py`、`assets` 图标一并打入；运行时 `sys.frozen` 为真，资源目录为 `_MEIPASS`；
  - `build_exe.py` 会先做**界面依赖自检**（`find_spec("PyQt6" / "qfluentwidgets" / "qframelesswindow")`），
    缺包直接报错退出 —— 否则会打出一个「双击就闪退、用户完全看不出原因」的 exe。
  - **版本号只有一个来源**：`export.VERSION`。三处 `User-Agent` 与 `build_exe.py` 的
    `--version-file` 都从它读；版本资源脚本在 `BUILD` 目录临时生成（不入库），
    `filevers` 补成四元组（`1.3.0 → (1,3,0,0)`），否则 PyInstaller 会在打包时结构报错。
  - `--hidden-import` 必须**显式**列出 `fullcheck`、7 个 `ui.*` 与 `win32crypt`：
    前两者靠静态 import 被发现，而它们的 import 都被 `try/except` 包成「可缺省」，
    将来改成 `importlib.import_module` 就会静默漏包；`win32crypt` 是 DPAPI 加密
    Token 用的，pywin32 只把「被 import 到的子模块」打进包，不声明就不在包里。
  - **产物目录清理**：打包成功（`exe.exists()` 为真）后调 `_purge_token_cache(DIST)`
    删掉 `gh_token_cache.json*`（逐文件走 `remove_locked_artifact`——Windows 上文件被
    占用时直接 `unlink` 会 `PermissionError`，而 `rename` 通常能成功）。位置必须在成功
    分支 —— 放在 `run(args)` 后面会在 PyInstaller 失败时把用户本机的组合缓存白删。
    清理后由 `_find_secrets(DIST)` 复核：**只要还有残留，`main()` 就 `return 1`**。
    Token 本身是 DPAPI 密文（换机换账户解不开），但文件里 6 个内网仓库名与 out 路径
    是明文的，所以这条按「凭据不得随产物外发」硬处理，不再只是告警。
  - Qt 侧要显式排除用不到的重依赖（`numpy` / `scipy` / `pandas` / `matplotlib` / `PIL` / `cv2` /
    `tkinter` / `PyQt6.QtQuick` / `QtQml` / `QtMultimedia` / `QtWebEngine*` / `QtPdf` / `QtDesigner`），
    **但必须保留 pywin32（`win32com`）**：`qframelesswindow` 的无边框窗口要 `win32comext.shell`，
    排掉会启动即崩（实测 `ModuleNotFoundError: win32com`）。
  - **实测体积（PyInstaller 6.18.0 / PyQt6 6.7.1 / qfluentwidgets 1.11.3 / onefile）**：

    | 配置 | 体积 |
    |---|---|
    | 旧 Tkinter 版（历史产物） | 15.42 MB |
    | 不排除任何模块 | 97.80 MB |
    | **当前配置（显式排除上列重依赖）** | **39.78 MB**（后实测 39.95 MB，属 Qt/依赖小版本漂移） |

    多出来的约 59 MB 全是 qfluentwidgets 毛玻璃 `AcrylicBrush` → `common/image_utils.py`
    顶层 `import numpy / PIL / scipy` 间接引入的科学计算栈。
  - **观察项（不列为缺陷）**：`--exclude-module PyQt6.QtPdf` 只挡 Python 模块层，
    PyInstaller 仍会把 `PyQt6/Qt6/plugins/` 整个插件目录收进来，于是
    `imageformats/qpdf.dll` 与 `Qt6Pdf.dll` 仍在包里。体积影响很小（属正常余量）；
    要再瘦身得用 post-build 剔除或 `--add-binary` 白名单，不在当前范围。
  - 默认用 **Mica（Win11 原生 DWM 背景材质）**，不启用 `AcrylicBrush` 毛玻璃，这样才不需要 numpy/scipy；
    缺依赖时 `acrylic_label` 自身有 `try/except ImportError` 兜底，毛玻璃自动退化为纯色。
  - 中间产物路径可用环境变量覆盖（`MIRROR_BUILD_DIR` / `MIRROR_DIST_DIR`），
    用于「Python 无权在项目目录建子目录」的受限环境。
  - 删除旧 exe 时**不能直接 `unlink`**：Windows 上旧 exe 即使进程已退出也可能残留句柄导致
    `PermissionError`，但 **rename 通常能成功** → `remove_locked_artifact()` 先改名再删。
- `copy_viewer` 从 `app_root()/viewer` 复制到输出目录，**按白名单逐文件复制**（`index.html` / `css/app.css` / `js/app.js` / `js/gitgraph.js`），缺文件会直接报错；新增 viewer 文件必须同步该白名单。

## 8.1 多仓库总览（hub）

多个镜像放在**同一个父目录**时，父目录可以有一个总览入口页。这是**可选功能**：
不传 `--hub-root` 时导出行为与以前完全一致，不会碰任何上级目录。

### 目录布局

```
<父目录>/                        ← --hub-root
├── index.html                   总览入口（版本戳不符时覆盖）
├── repos.js                     清单：window.GH_HUB.order = ["仓库文件夹", ...]
├── _hub/                        系统文件（下划线前缀，与项目文件夹区分开）
│   ├── app.css                  项目页那份 css/app.css 的副本（总览与项目页共用同一套尺寸）
│   ├── hub.css                  总览独有样式（两层侧栏 / 嵌入布局 / 仓库表）
│   ├── hub.js                   加载 / 汇总 / 贡献墙 / 项目切换
│   └── version.json             版本戳：{"version": N, "files": [...]}
├── RepoA/                       普通镜像包（内容不变）
└── RepoB/
```

总览的系统文件统一放 `_hub/`，不再与项目文件夹平铺混在一起：下划线前缀在 Windows
资源管理器里排在字母项目之前，一眼能分出「系统文件 / 项目内容」。

#### 入口页的版本戳

`_hub/version.json` 记录 `export.HUB_ASSET_VERSION`。`write_hub_root()` 的行为：

| 情况 | 入口页与 `_hub/*.css|js` | 说明 |
|---|---|---|
| 目录为空（首次生成） | 写入 | 并写下版本戳 |
| 版本戳 == 当前版本 | **不写** | 同版本重跑导出不冲掉用户手改的入口页 |
| 版本戳 != 当前版本（含缺失/损坏） | **覆盖** | 程序升级后重新导出即自动更新；旧 `hub/` 目录同时清理 |
| `repos.js` | 永远「读旧 → 追加 → 原子替换」 | 与版本无关 |

改 `viewer/hub/` 下任何文件、或改变入口页的引用结构时，**必须同时把
`HUB_ASSET_VERSION` 加一**，否则老目录不会更新——这正是「界面改了但用户看到的还是旧版」的成因。
旧布局的 `hub/` 目录在升级时只删我们生成的那三个文件名，不整目录递归，避免误删用户自放的东西。

### 实现要点（改 `viewer/hub/` 前先读）

- **`file://` 下能做什么、不能做什么**（均已实测）：
  - 能用 `<script src="子目录/data/x.js">` 读兄弟目录；动态 `createElement("script")` 也可以；
  - **不能用 `fetch`** 读本地 JSON（浏览器拒绝），所以数据只能是 `.js` 赋值文件；
  - **不能用 ES module**（动态 `import()` 报 `Failed to fetch dynamically imported module`）；
  - iframe 能正常渲染兄弟目录的页面，但 `contentDocument` 为 **null**：外层读不到也改不了
    项目页内部状态，只能靠 URL 传参 + 重建 iframe；
  - 父子页之间的 `postMessage` **双向可用**；
  - **Windows 目录联接（junction）/ 符号链接不被跟随**：项目包必须是真实目录，否则
    加载时 `onerror`、总览页报「缺少 xxx.js」。
- **目录名必须逐段 `encodeURIComponent`**：`encodeURI` 对空格与 `#` 会静默失败
  （`#` 后面的部分被当作 fragment 丢掉），这类失败没有报错、只在 `onerror` 里体现。
- **加载一个 `data/*.js` 后必须立刻取快照并清空全局键**：下一个文件会覆盖同名
  `window.GH_DATA[name]`，不立刻取就会拿到别的仓库的数据。
- **两阶段加载**：阶段一 `meta/prs/issues`（先出计数与打开列表），阶段二
  `commits/tags/releases`（补贡献墙与 Commit/Release 数字）。阶段二未完成时这些数字
  显示 `…` 而不是 `0`——显示 0 会被误读成「该仓库确实没有提交」。
- **统计由前端现算，不预生成摘要文件**：某个仓库的 `data/*.js` 被单独更新时，
  总览页的总览 HTML 不会跟着重写；只有现算才能保证数字是当前的。
- **口径必须与项目页一致**（改一处必须同步另一处，否则同一仓库在两页上数字不同）：
  - 时间分桶固定**北京时间 UTC+8**，与查看机时区无关；
  - 打开中的 PR = `state === "open" && !merged`；打开中的 Issue = `state === "open"`；
    draft 不排除（项目页也没排除）；
  - 贡献墙逐日来源同项目页 `getActivityIndex()`；Tag 日期按「同名 Release → 指向的 commit」
    回退，都取不到则不计入并显示「另有 N 个 Tag 日期未知」；
  - 跨仓库查找 tag 指向的 commit 用**全局 sha 索引**，不逐仓库查：同一份代码可能被拆到
    多个仓库镜像里。
- **项目页的受控参数**（由本项目页 `js/app.js` 消费，不带参数时行为与以前一致）：
  - `?embed=1` 隐藏自身侧栏（否则总览页会出现两层侧栏）；
  - `?view=<视图>` 指定初始视图，只认白名单，非法值退回 `overview`；
  - `?num=<编号|sha|名称>` 打开对应条目详情（PR/Issue 用编号，Commit 用 sha，
    Release/Branch 用名称）。
- **`repos.js` 必须「读旧 → 追加 → 原子替换」**：整块重写会把之前登记的项目全部抹掉；
  用 `tmp` + `os.replace` 保证并发写不会留下半个文件。已存在的项不重复追加。
- **`index.html` 与 `_hub/*.css|js` 只在版本戳不符时写入**（见上「入口页的版本戳」）：
  同版本重跑不冲掉用户手改的入口页，程序升级后重新导出才覆盖。
- **`--hub-root` 必须在任何网络请求之前校验**（必须是 `--out` 的上级目录）：
  参数写错却先跑完半小时的拉取再报错，用户会白等一轮。


## 9. 实施约束

1. 新增数据集时，必须同时更新：
   - `export.export()` 中的 `writes` 字典；
   - `data/manifest.json`（由代码写出）；
   - `viewer/index.html` 的 script 加载顺序；
   - `viewer/js/app.js` 的读取与渲染逻辑；
   - 本文档与 README 的字段说明。
2. 修改精简字段（`map_*`）时，检查查看器是否依赖被删字段；旧增量缓存可能仍含旧结构，读侧要兼容或提供一次性迁移。
3. 查看器必须继续兼容 `file://`：禁止依赖 `fetch` 拉本地 JSON，必须使用 `data/*.js` 脚本注入。
3.1 **新增 `viewer/` 下的文件时，必须同步 `export.copy_viewer()` 的白名单**（如 `js/gitgraph.js`），否则导出包缺文件、内网打开即报错；`build_exe.py` 用 `--add-data` 整目录打包 `viewer/`，无需改动。
4. 新增 CLI 参数时：在 `export.main()` 注册、在 GUI `_collect_args` 映射（若 GUI 需要）、在 README/ARCHITECTURE 同步。
5. 改 Token 缓存格式时，保持 `gh_token_cache.json` 可读、可清除，且永不进入导出输出目录；新增字段须给默认值，并保证旧版（v1 按 Token 平铺、v2 明文 `token`）都能迁移，不得丢弃用户已存的 Token。**Token 落盘必须是密文**（`token_enc`）；解密失败只置空该组合的 Token 并标记 `token_needs_refill`，不得让整份缓存被判为损坏。
6. 回归验证建议：
   - 无网打开 `preview/index.html` 检查查看器；
   - 对同一输出目录连续跑两次增量导出，确认缓存命中日志；
   - `--skip-details` 与全量各跑一遍小仓库，确认 `data/*.js` 仍能被 `parse_data_js` 解析；
   - 组合（profile）相关：
     - 用一份 v1 旧缓存启动，确认自动迁移为 profiles，且**每条 Token 自己的 repo 不被 last_repo 覆盖**；
     - 建 A、B 两个组合来回切换，确认仓库/输出目录/Token/上限/开关整体跟着换、互不串；
     - 导出期间组合按钮应为禁用态（防止中途保存被工作线程的旧快照覆盖）；
     - 删除当前组合后，界面加载的组合应与重启后加载的一致（都走 `active_profile()` 的最近使用回落）。
