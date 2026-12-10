# Mirror_export

在外网把 GitHub 仓库导出成**自包含静态站**，用 U 盘拷进内网，双击 `index.html` 即可浏览 PR / Issue / Commit / Tag / 源码，无需联网、无需写权限。

## 你需要什么

| 环境 | 要求 |
|------|------|
| 外网 | `dist/Mirror_export.exe`（图形界面，免装 Python），或 Python 3.8+ 跑 `export.py`；源码跑图形界面另需 `PyQt6` + `PyQt6-Fluent-Widgets` |
| Token | GitHub Personal Access Token，权限勾选 `repo`（私有库） |
| 内网 | 任意现代浏览器（Chrome / Edge） |
| 传输 | U 盘 / 文件拷贝 |

## 外网导出（一次性）

### 方式 A：图形界面 exe（推荐）

把 `dist/Mirror_export.exe` 拷到外网机器，双击打开（Windows 11 Fluent 风格界面，支持跟随系统深浅色，右上角按钮可在 跟随系统 / 浅色 / 深色 之间切换）：

1. **选「组合」**：一个组合 = 仓库 + 输出目录 + Token + 数量上限 + 各选项，选一下就全部带出来
2. 新建项目：填好各字段后点 **另存为…**，起个名（如 `A项目-产品库`），之后下拉里直接切
3. 改完字段点 **保存** 写回当前组合；也可 **重命名** / **删除**
4. Token 直接填在输入框（切组合时自动带出）；勾 **显示明文** 可查看完整 Token，默认掩码显示
5. 默认勾选 **增量导出**：只拉有变化的 Commit / PR / Issue / README，其余复用上次缓存
6. 点 **开始导出**
7. 完成后点 **打开输出目录**，把整个文件夹拷进内网

配置缓存文件：默认在 **exe 同目录的 `gh_token_cache.json`**（保存全部组合：仓库、输出目录、Token、选项）。
若该目录不可写（放在 `Program Files`、只读 U 盘等），会自动改用
`%LOCALAPPDATA%\Mirror_export\gh_token_cache.json`，配置不会丢。
旧版缓存（按 Token 平铺的格式）首次启动会**自动迁移**成组合，无需手动处理。

界面小提示：`Enter` 直接开始导出（导出中或检查中只会提示「正在忙」，不会并发起第二个任务），
`Ctrl+Shift+L` 清空日志；日志区**右键**可复制 / 另存为 / 清空；
右上角按钮切换 跟随系统 / 浅色 / 深色。

导出中途想停下：点「开始导出」左边的 **中断导出**。它是协作式中断——导出核心在下一个
检查点退出，**通常 0.2 秒内**（实测 30~200ms）。即使正卡在网络请求上，也不会等超时：
在途请求会被直接放弃（发出去的那一次请求收不回来，GitHub 那边仍会计入配额）。
中断后**不回滚**已产出的内容，也没有断点续传；重新点「开始导出」会走增量，已下载的
图片与文件内容会命中缓存复用。

#### 打包 exe（开发者）

```powershell
# 需要装有界面依赖的解释器（PyQt6 + PyQt6-Fluent-Widgets）
pip install PyQt6 PyQt6-Fluent-Widgets
python build_exe.py
```

- 产物：`dist/Mirror_export.exe`，**单文件约 39.8 MB**（旧 Tkinter 版为 15.4 MB，换成 Qt 后的正常增量；
  后续实测 39.95 MB 属依赖小版本漂移）。
- 脚本会先做**界面依赖自检**：缺 PyQt6 / qfluentwidgets / qframelesswindow 直接报错，
  而不是打出一个双击就闪退的 exe。
- 体积构成：Qt 运行库（`Qt6Core/Gui/Widgets` + `opengl32sw` + 插件）约 50 MB、
  PyQt6 绑定层约 10 MB、`python311.dll` 5.5 MB、pywin32 约 7 MB。
- 脚本显式排除 `numpy` / `scipy` / `PIL` / `cv2` / `tkinter` / QtQuick / QtQml 等重依赖
  （qfluentwidgets 的毛玻璃模块会间接拉进科学计算栈，约 +59 MB；本项目默认用 Mica 不用毛玻璃）。
  **必须保留 pywin32**：`qframelesswindow` 的无边框窗口依赖 `win32comext.shell`，排掉会启动即崩。
- 受限环境（Python 无权在项目目录建子目录）可用环境变量把中间产物挪走：
  `MIRROR_BUILD_DIR`（work/spec）、`MIRROR_DIST_DIR`（最终 exe）。
- 打包成功后脚本会清掉 `dist/` 里的 `gh_token_cache.json*` 并**复核**：仍有残留就返回非 0
  （Token 是 DPAPI 密文，但文件里的仓库名与输出路径是明文，不能随产物外发）。
- 查版本：`dist/Mirror_export.exe --version` 或 `python export.py --version`。

#### 验收脚本 `accept.ps1`

```powershell
# 联网验收（默认）：需要 $env:GITHUB_TOKEN，或本机 dist\gh_token_cache.json 里能解密的 Token
powershell -NoProfile -ExecutionPolicy Bypass -File .\accept.ps1 -Package <镜像包>

# 明确只跑离线部分
powershell ... -File .\accept.ps1 -Package <镜像包> -Offline

# 只验证断言层本身（用合成坏数据反向证明它会失败）
powershell ... -File .\accept.ps1 -SelfVerify
```

任一步不满足都以非 0 退出码结束。它断言三件事：

- **退出码**：联网模式必须为 0；离线模式接受 0 或 2。
- **报告新鲜度**：`log/full-check.json` 的 mtime 必须晚于本轮开始时刻，否则判失败
  （防止拿上一轮的旧结论当本次验收）。
- **报告总状态**：联网模式 `summary.status` 必须是 `complete`；离线模式只打印、不要求
  complete（没联网就不该宣称完整，这一条收紧留给后续改造），但仍会告警。

**取不到 Token 且没加 `-Offline` 时直接失败**，不再静默降级为离线检查——那会让「全部通过」
失去证明力。

#### 关于「组合」

一个组合 = 一套完整的导出参数，打包保存、整体切换，多个项目互不干扰：

| 字段 | 说明 |
|------|------|
| 名称 | 组合的显示名，出现在下拉里（如 `A项目-产品库`） |
| 仓库 | `owner/name` |
| 输出目录 | 该项目的导出目标目录 |
| Token | 该组合专属 Token（可与其他组合不同） |
| 数量上限 | PR / Issue / 每轮 Commit / Tag |
| 选项 | 跳过 diff、缓存源码、覆盖输出目录、增量导出 |

按钮含义：

- **保存**：把当前各字段写回下拉里选中的那个组合
- **另存为…**：用当前字段**新建**一个组合（复制一套改仓库，是最快的多项目做法）
- **重命名 / 删除**：管理组合
- **清除缓存**：删掉本机全部组合（含 Token），慎用

典型用法：第一次填好 A 项目的所有字段 → 点【另存为…】起名 `A项目` → 再改仓库/输出目录/Token（若不同）→ 再点【另存为…】起名 `B项目`。之后在下拉里切换即可，仓库、路径、Token、上限、选项会**一起**换过来。

三个细节：

- **导出期间**整个参数区会锁住（仓库 / 输出目录 / Token / 数量上限 / 各选项 / 组合下拉与按钮 / 清除缓存），文字与方块变灰、无法编辑，导出结束自动恢复。
  这是为了不让中途的修改被导出任务结尾的写回覆盖掉（任务结束时会把**开始时**的参数存进组合，若期间改过就会出现「界面是新值、缓存是旧值」）。
- **删除当前组合后**，界面会自动切到最近用过的那个组合，和下次启动时加载的组合保持一致。
- 缓存文件若损坏，会被改名成 `gh_token_cache.json.bad` 留档，程序从空配置重新开始，不会直接把原内容写没。

缓存文件是纯文本 JSON，形如：

```json
{
  "version": 3,
  "profiles": [
    {"name": "A项目-产品库", "repo": "ownerA/repoA", "out": "D:\\mirror\\repoA",
     "token_enc": "dpapi:AQAAANCMnd8BFdERjHoAwE/Cl+sBAAAA...", "max_prs": 80,
     "max_issues": 80, "max_commits": 100, "max_tags": 50,
     "skip_details": false, "include_contents": true, "force": true, "incremental": true,
     "last_used": "2026-10-12T07:33:18Z"}
  ],
  "active": "A项目-产品库"
}
```

> Token 用 **Windows DPAPI 加密**保存在 `token_enc` 里，绑定本机当前用户账户：
> 把文件拷到别的机器或别的账户**解不开**，只会让该组合的 Token 变空、其他字段照常可用。
> 在不支持 DPAPI 的平台（非 Windows）上会如实退回明文 `token` 字段。

导出包内：`data/*.js` + `assets/.index.json`（文件/图片 blob sha、正文外链图 `ext:<url>`，用于判断变化）。
PR / Issue / Release 正文里的截图（如 `user-attachments`）会下载到 `assets/externals/`，映射写在 `meta.image_map`，内网可离线显示。

### 方式 B：源码（需要 Python 3.8+）

导出核心 `export.py` 只用标准库；**图形界面**（`app_gui.py` + `ui/`）另需
`PyQt6` 与 `PyQt6-Fluent-Widgets`：

```powershell
python -m pip install PyQt6 PyQt6-Fluent-Widgets
python app_gui.py
```

只用命令行导出则不需要上面两个包：

```powershell
# 1. 进入本目录
cd Mirror_export

# 2. 设置 Token（PowerShell）
$env:GITHUB_TOKEN = "ghp_你的token"

# 3. 导出
python export.py --repo 67762961/Csv_reader

# 可选参数
python export.py --repo 67762961/Csv_reader --out gh-mirror --force
python export.py --repo 67762961/Csv_reader --max-prs 100 --max-commits 300
python export.py --repo 67762961/Csv_reader --skip-details   # 只要列表，不要 diff，更快
python export.py --repo 67762961/Csv_reader --max-branches 50   # 限制分支数（默认 100）
python export.py --repo 67762961/Csv_reader --max-branch-diffs 0  # 不拉分支提交的逐条 diff
python export.py --repo 67762961/Csv_reader --no-branches      # 完全不要分支数据
python export.py --repo 67762961/Csv_reader --out D:\mirrors\Csv_reader --hub-root D:\mirrors
                                                               # 同时登记进多仓库总览（见「多仓库总览」）
```

CMD 用法：`set GITHUB_TOKEN=ghp_xxx` 再运行。

导出完成后会生成类似：

```
gh-mirror-67762961-Csv_reader-20260914/
  index.html
  css/app.css
  js/app.js
  js/gitgraph.js     # 分支树泳道布局
  data/*.js
  assets/            # README 树内图片
  assets/externals/  # PR/Issue/Release 正文外链图片
```

把**整个文件夹**拷到 U 盘。

## 内网查看

1. 拷贝文件夹到内网任意位置
2. 双击 `index.html`
3. 左侧切换：项目概览 / PR / Issue / Commit / Tag / Branch / 版本对比 / 文件浏览
4. 详情页顶部「← 返回」回到上一个浏览页（如 PR → Commit 后返回 PR）；无更早历史时回对应列表

> 数据以 `data/*.js` 加载，兼容 `file://` 协议，无需起本地服务器。

### 多仓库总览（可选）

多个镜像放进**同一个父目录**后，可以在该目录下生成一个总览入口页，一次看到所有仓库的
打开中 PR / Issue、合并贡献墙与各项总数。

**图形界面**：勾选「选项」里的 **同时更新总览库**，导出完成时会把本项目登记进
**输出目录的上一层**。若那一层既没有 `repos.js`、也没有其它镜像包，会先弹确认框
显示将要建在哪里，点「取消」则本次不登记。

**命令行**：

```powershell
# 第一次导出：把包放到 D:\mirrors\RepoA，并登记进总览
python export.py --repo owner/RepoA --out D:\mirrors\RepoA --hub-root D:\mirrors

# 之后每个仓库同样指定同一个 --hub-root，会自动追加到清单
python export.py --repo owner/RepoB --out D:\mirrors\RepoB --hub-root D:\mirrors
```

拷到内网后双击 `D:\mirrors\index.html`：

- 左侧第一层是「总览 / 项目」，第二层是「项目内容」（选中项目后才出现）
- 总览页显示全部仓库的 PR / Issue / Commit / Release / 打开中数量、合并贡献墙、
  跨仓库「打开中的 PR / Issue」列表、仓库明细表
- 点仓库名进入对应项目页（项目页自身侧栏会隐藏，屏幕上只有一层侧栏）；
  再点一次同一个仓库回到总览层
- 点「打开中的 Issue / PR」里的任意一条，直接落在该项目的这条详情

注意：

- **`--hub-root` 必须是 `--out` 的上级目录**，两者必须在同一棵目录树里（总览页靠相对路径找项目包）。
  参数不合法时会在**开始拉取之前**就报错退出。GUI 勾选框用的正是「输出目录的上一层」，
  所以把 `--out` 填成 `D:\mirrors\RepoA` 这种带仓库名的形式才是对的。
- 不传 `--hub-root`（或 GUI 不勾选）时导出行为与以前完全一致，不会碰任何上级目录。
- `repos.js` 是清单，**不要手工删**：删了总览页就看不到已登记的项目（重新导出可补回）。
  手工编辑它是可以的，导出时的追加会保留你写入的其它项目。
- 总览的系统文件集中在 `_hub/` 目录（下划线前缀，在资源管理器里排在项目文件夹之前，不易与项目混淆）；
  根目录只留入口 `index.html` 与清单 `repos.js`。
- **入口页与 `_hub/` 里的样式脚本随导出版本自动更新**：每次导出会在 `_hub/version.json` 记一个版本号，
  和当前程序里的版本不一致才会覆盖。所以同版本重跑不会冲掉你手工改过的入口页；
  而升级程序后重新导出一次，旧的入口页会自动换成新版（旧版 `hub/` 目录也会被清理）。
  想强行重置，删掉 `_hub/version.json` 再导出即可。
- `file://` 下所有本地页面共享同一个 origin，浏览器会给这类页面发 `localStorage` 等能力；
  本项目不使用它们，但请知悉这一点。
- 只承诺 **Chrome / Edge**：`file://` 的脚本加载行为依浏览器内核而定，其它浏览器未验证。
- 目录名可以含中文、空格与 `#`；但**不要用 Windows 的目录联接（junction）或符号链接**
  来摆放项目包——浏览器不跟随链接，总览页会报「缺少 xxx.js」。

## 功能说明

项目概览页含 GitHub 风格贡献墙：按日汇总 Commit / PR / Issue / Tag / Release，颜色越深表示当日贡献越多；热力图默认横滑至最右侧。墙下方可按 1 天 / 7 天 / 30 天 / 90 天 / 365 天 / 从最初 / 自定义天数查看分类汇总（只影响汇总行，不缩放热力图）。

> 所有时间（列表的「更新于」、导出时间、贡献墙的日期分桶）一律按**北京时间（UTC+8）**显示，
> 与导出机、查看机所在时区无关。这样同一份镜像在任何机器上看到的数字都一致。

- **PR 列表**：筛选打开 / 已合并 / 已关闭，点进详情看描述、评论、文件 diff；正文 Markdown 图片若已导出则本地显示；详情内可点 commit / `#N` 等站内跳转，用「← 返回」回到上一浏览页
- **Issue 列表**：同样支持筛选与详情评论；评论中的图片同样走 `image_map` 本地化
- **Commit**：默认显示默认分支的提交历史，含完整 message；顶部下拉可**切换分支 / 标签**，查看该 ref 可达的提交（像 GitHub 一样按分支看历史）。列表默认显示最近 150 条，可按 `150 / 300 / 600 / 全部` 切换档位，或点「加载更多」逐批追加；搜索时跨全部提交匹配、不受档位限制
- **Tag / Release**：标签与发行说明；body 中的图片同样会被下载
- **Branch**：顶部是 **分支树（VSCode Git Graph 风格泳道图）**——彩色泳道、平滑曲线、合并提交用空心圆标出，分支与标签贴在对应提交上（虚线空心点表示「该提交不在镜像里」）；分支树默认显示最近 150 条，同样支持档位切换与「加载更多」，且**加载后左侧泳道宽度保持不变**；下方是分支清单（默认分支标记、protected、短 sha、头部提交摘要、与默认分支的领先/落后条数）；点进详情看该分支独有的提交与文件差异——每个独有提交可展开查看自己的 diff。**分支列表是快照**：上游删掉的分支，镜像里也不再保留（Github 上删了就看不到了，本项目是只读镜像，就该如此）；与 commit 的「无限累积」语义相反
- **版本对比**：base / head 可选**分支或标签**，像 GitHub 一样看「head 相对 base 领先/落后多少、分叉点在哪、head 独有哪些提交」。默认是「默认分支 → 最新标签」。文件差异只在导出时预计算过的情况下显示（内网不能现算任意两点的 diff）：默认分支 ↔ 某分支用分支详情页缓存的那份，标签 ↔ 上一标签用 Release 缓存的那份；方向相反时不做展示（增删会对调）
- **文件浏览**：默认分支文件树 + 已缓存的文本源码

**评论抓取范围**（与上次导出是否完整直接相关，值得单独说明）：

- **Issue 与 PR 的对话评论都会抓**（`/issues/{n}/comments`），含作者、时间与正文，正文里的外链图同样下载到 `assets/externals/`，查看器详情页可直接阅读。
- **PR 的行级评审意见（review comments）不在镜像范围内**：当前查看器不渲染它，镜像只保留一个 `review_comments` 计数占位（该数据未知时为 `null`，而不是编造成 0）。
- 判断「评论抓没抓到」看两个标记，**不可混用**：Issue 用 `comments_fetched`，PR 用 `pr_comments_fetched`。`/pulls` 列表接口不返回评论计数，旧版本曾据此把 PR 评论恒判为「已抓取」，导致 PR 对话评论从未真正下载——新版本已换键修正，老包重导一轮即可补齐。

## 检查镜像是否全量

导出会受数量上限（`--max-prs` / `--max-issues` / `--max-commits` 等）约束，撞上限时是**静默截断**——
包里没有痕迹，内网打开也看不出。想确认「上次导全了没」，不用重跑一遍：

- **图形界面**：点操作栏的 **检查全量**（「开始导出」右边）。十秒内出结论，日志里逐项列出，顶部弹提示条；
- **命令行**：

```powershell
# 联网检查（需要 Token）：与 GitHub 当前状态比对，列出缺哪些
python export.py --check-full --out D:\mirrors\Csv_reader

# 只看本地：不联网，查包自身空洞与历史断链（不需要 Token）
python export.py --check-full --check-offline --out D:\mirrors\Csv_reader
```

> **本机 PowerShell 特别说明**：上面的 `python` 在**开发机**上跑不起来
> （PATH 里的 `D:\ENGINEERING\Python\python.exe` 是需要提权的启动器，报
> `请求的操作需要提升 (os error 740)`）。本机请换成可执行的解释器路径：
>
> ```powershell
> & 'D:\ENGINEERING\Python\_dsh_probe2.exe' export.py --check-full --out D:\mirrors\Csv_reader
> ```
>
> 另外**不要用 `python3`**：本机它命中 Windows Store 占位程序，静默失败、
> 零输出、退出码 0，看起来像执行成功其实什么都没跑。

结果写在包里 `log/` 目录下的 `full-check.md`（人读，可直接发给同事）与 `full-check.json`（机器可读）。
检查结束后界面会弹一条**两句话总结**：有漏时黄色（第一句说漏了什么，第二句说要把哪个设置调到多少），
没漏时绿色一句「全量检查通过，镜像已包含全部内容」。
退出码 `0` = 完整，`2` = 不完整或无法判断，便于脚本里判断。

结论分**四种**，不要混着看：

| 状态 | 含义 |
| --- | --- |
| 完整 | 本地已覆盖远端当前状态 |
| 不完整 | 有确凿证据：撞上限 / 确认没抓到 / 远端多出提交或文件 / 文件树被截断 |
| 无法判断 | 拿不到远端总数（网络或权限），或旧包没记录当时的参数、而这一项恰好只能靠参数判 |
| 已跳过 | 该项是导出时用 `--skip-details` / `--no-contents` / `--no-assets` / `--no-branches` 主动跳过的，不算缺 |

两个必须知道的点：

- **检查只判定、不补拉**。补齐的方式是再导出一轮——增量导出会复用已有缓存，不会重下未变内容。
  报告里会直接给出建议参数（例如「把 `--max-prs` 调到 29」）。
- **旧包会报「无法判断」而不是「缺」，但只在真判不了的时候**。旧包没记录「当时用了多少上限、
  开没开跳过选项」，**能证明抓到了的项仍显示「完整」**（例如 664 条 commit 都有 diff），
  只有「说不清是跳过还是失败」的项才报「无法判断」；用新版本重导一次之后全部变成可比状态。

## 限制（设计如此）

| 限制 | 原因 / 调节 |
|------|-------------|
| 只读 | 不写回 GitHub，内网本来就无外网 |
| 默认数量：GUI 80 PR / 80 Issue / 100 Commit / 50 Tag；CLI 为 `--max-prs 0` `--max-issues 0` `--max-tags 0`（0=全部）、`--max-commits 100` | 控制包体积，可用 `--max-*` 调大；CLI 默认不限 PR/Issue/Tag，大仓库请显式限制 |
| 单文件 >400KB 不缓存正文 | 只保留文件树条目 |
| 二进制不缓存 | `.mat` / `.png` / `.xlsx` 等仅列路径 |
| 单张图片 >2MB 不下载 | 树内图与 PR/Issue 正文外链图共用上限；`--no-assets` 则全部跳过 |
| 版本对比是近似 | 完整 compare API 可再扩展 |
| 速率限制 | Token 配额约 5000 次/小时。遇到限流会按 `Retry-After` → `X-RateLimit-Reset` → 60s 三段式自动等待；权限不足的 403 会立刻报错而不是白等 |
| 请求已启用 gzip | API 响应按 `Content-Encoding` 自动解压，实测带宽约为不压缩时的 1/4~1/6。图片不压缩（与 2MB 上限的判定方式冲突） |
| `api.github.com` 复用连接 | 走代理时每请求省约 137ms。图片等会 302 的地址不走复用（`http.client` 不跟随重定向） |
| 并发拉取 | Commit diff / 文件内容 / 图片三段并发（默认 6 路、8 请求/秒），实测约 4~5 倍。撞到限流会**全局**降速，不是各自重试——实测「各自重试」的裸并发反而比串行慢 2.4 倍 |

## 精简包（只要代码不看 PR）

```powershell
python export.py --skip-details --no-contents --max-prs 20 --max-commits 50
```

## 本地预览（无 GitHub 时）

目录内 `preview/` 已是完整演示包（白色主题），双击即可：

```powershell
Start-Process C:\_TOOLS\Mirror_export\preview\index.html
```

## Token 安全

- Token 只在外网导出机环境变量或 GUI 组合中使用，**不会写入**导出包
- 导出包不含认证信息，可安全拷入内网
- 建议使用 fine-grained token 或 classic token，用完可撤销
- GUI 里 Token 默认**掩码显示**，勾【显示明文】才看得到完整值
- 本机 `gh_token_cache.json` 内的 Token 用 **Windows DPAPI 加密**（`token_enc` 字段），绑定当前用户账户；拷到别的机器解不开，只会让该组合需要重填 Token
- 需要清掉本机保存的 Token：点【清除缓存】（会连同所有组合一起删除），或直接删掉该 json 文件

## 定期更新建议

1. 外网执行 `export.py`（加 `--force`）
2. 把新输出目录拷入内网，替换旧目录
3. 旧目录可归档保留，便于对照历史快照

## 跑自动化测试

测试用标准库 `unittest`，**不联网**、不写项目目录，约 8 秒跑完。

```powershell
# 在仓库根目录执行（含 export.py / fullcheck.py 的那一层）
& 'D:\ENGINEERING\Python\_dsh_probe2.exe' -m unittest discover -s tests -q
```

期望最后一行是 `OK`（`OK (skipped=N)` 也属正常）。

> **用例数会随解释器与平台不同而变化，这是正常的**：`tests/test_notice_bar.py`
> 与 `tests/test_window_states.py` 依赖 PyQt6，`tests/test_token_encryption.py` 的
> DPAPI 用例依赖 Windows + pywin32，`tests/test_viewer_js.py` 依赖本机装了 `node`。
> 条件不满足时那些用例**被跳过**而不是失败（本机 3.11 + PyQt6 + node 环境 466 个）。
> 所以判断标准是「`OK` 且 `FAILED` 为零」，**不要**拿总数当基线。

> **本机解释器注意**（实测，别照抄网上的写法）：
>
> - `python`：本机 PATH 指向 `D:\ENGINEERING\Python\python.exe`，它是需要提权的启动器，
>   在 PowerShell 里报 `请求的操作需要提升 (os error 740)`，跑不了。
>   上面那条 `_dsh_probe2.exe` 是可直接执行的等价解释器。
> - `python3`：**不要用**。本机它命中 Windows Store 占位程序，**静默失败、零输出、
>   退出码 0** —— 看起来像"全部通过"，实际一个用例都没跑。
> - 想确认解释器能跑：`& <解释器> -c "import sys; print(sys.executable, sys.version)"`。

只跑某一组用例（排查时更快）：

```powershell
& 'D:\ENGINEERING\Python\_dsh_probe2.exe' -m unittest tests.test_export_reuse -v
& 'D:\ENGINEERING\Python\_dsh_probe2.exe' -m unittest tests.test_full_check -v
```

改了以下任何一处，都必须重跑全量测试：增量复用判据
（`export.comment_reuse_ok` / `pr_reuse_ok` / `issue_reuse_ok`）、
全量检查判定（`fullcheck.offline_items`）、日志分级（`gui_core.classify_log_line`）、
阶段表（`export.STAGES` / `CHECK_STAGES`）。

