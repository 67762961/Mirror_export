### 项目概况与技术栈
- 本项目是 Mirror_export（GitHub 内网只读镜像导出工具）：在外网拉取仓库 PR / Issue / Commit / Tag / Release / 文件树，生成可拷入内网、用浏览器离线浏览的自包含静态站。
- 后端导出基于 Python 3.8+ 标准库（`urllib` / `json` / `argparse`），无 pip 依赖；图形界面使用 **PyQt6 + PyQt6-Fluent-Widgets**（`app_gui.py` 只做启动，界面在 `ui/`，与界面无关的逻辑在 `gui_core.py`），可打包为 `dist/Mirror_export.exe`。
- 前端查看器为纯静态 HTML/CSS/JS（`viewer/`），数据以 `data/*.js` 注入 `window.GH_DATA`，兼容 `file://` 协议，无需本地服务器。
- 内网侧只需任意现代浏览器，不依赖 Python、Node 或网络。

### 核心命令
- 先思考再编码；如有歧义，先确认需求再修改。
- 简单优先，不增加无关功能与重构。
- 精确修改，只改和任务相关的代码、注释和文档。
- 代码注释和说明文档统一使用中文。
- 代码与 .md 文件用 UTF-8 编码；必要时保持 CRLF 格式。
- 修改导出逻辑、增量缓存、数据结构或查看器视图前，必须先阅读 ARCHITECTURE.md，理解数据流和模块边界。
- 修改后要同步检查 README.md、ARCHITECTURE.md、AGENTS.md 中的目录结构、CLI 参数与 data 字段说明。

### 编码规范
- 导出核心统一放在 `export.py`：HTTP、分页、字段裁剪、增量合并、写出 `data/*.js`。
- 打包约定（改 `build_exe.py` 前先读）：① 打包前必须做**界面依赖自检**（`PyQt6` / `qfluentwidgets` / `qframelesswindow`），缺包直接报错，否则会打出「双击就闪退」的 exe；② 必须排除 `numpy` / `scipy` / `pandas` / `matplotlib` / `PIL` / `cv2` / `tkinter` / `PyQt6.QtQuick` / `QtQml` / `QtMultimedia` / `QtWebEngine*` / `QtPdf` / `QtDesigner`（qfluentwidgets 毛玻璃间接拉进科学计算栈，约 +59 MB）；③ **必须保留 pywin32**（`win32com`）——`qframelesswindow` 的无边框窗口依赖它，排掉启动即崩；④ 实测体积 **39.78 MB**（不排除任何模块是 97.80 MB，旧 Tk 版 15.42 MB），若将来启用毛玻璃 `AcrylicBrush` 必须取消 ② 的排除、体积回到约 98 MB；⑤ 删旧 exe **不能直接 `unlink`**——Windows 上旧 exe 即使进程已退出也可能残留句柄报 `PermissionError`，但 `rename` 通常能成功，用 `remove_locked_artifact()`；⑥ 受限环境（Python 无权在项目目录建子目录）用 `MIRROR_BUILD_DIR` / `MIRROR_DIST_DIR` 把中间产物挪到可写位置。
- 界面分层：`app_gui.py` 只做启动（补 `sys.path` / 依赖自检 / 创建 QApplication），`ui/` 放界面（`window.py` 控制器 + `panels.py` 布局 + `widgets.py` 小组件 + `theme*.py` / `icons.py`），与界面无关的逻辑（组合缓存、`__PROGRESS__` 解析、`LogWriter`）在 `gui_core.py`。**禁止在 `ui/` 里另写一份缓存读写或进度口径**——两条实现必然分叉，那正是这些语义以前反复出问题的地方。界面只通过 `export_mod.export(args)` 调用导出核心；进度依赖 stdout 中的 `__PROGRESS__{json}` 机器行。
- 进度由 `export.py` 顶部的阶段表驱动，**导出与检查是两张表**：`STAGES`（17 项，导出）与 `CHECK_STAGES`（6 项，`fullcheck.run()`），由 `set_stage_table(kind)` **整表切换**。**新增阶段必须登记到对应的那张表**，否则该段进度会缺失；阶段内高频循环用 `make_throttle(1)` 按每 1% 节流上报，且**命中增量缓存的条目也要计入 done**（上报点放在 `continue` 之前），否则纯增量导出时进度条会长时间不动。`_SEEN_STAGES` / `_STAGE_DECLARED` / `_LAST_OVERALL` 是**单轮状态**，同一进程内连续导出（GUI 切换组合再导出）必须在 `export()` 开头调用 `reset_progress()`（`set_stage_table()` 内部已含），否则上一轮遗留的 100% 会让新一轮首帧直接冲到 100%。机器行字段与跳过阶段的折算规则见 ARCHITECTURE.md「进度协议」。
- **阶段表禁止追加**（issue #30 实测）：把检查阶段 `append` 进 `STAGES` 会让导出最后一帧的 `overall` 从 100 掉到 96~98——新阶段从未上报却进了 `live_weight` 分母（`skipped_names` 只剔除「本轮确实跳过的」，不剔除「还没走到的」）。日志正常、只有进度条永远差一截，属静默回归。`tests/test_stages.py` 有反面用例钉住这条；表名拼错会直接抛 `ValueError`（不静默降级成「进度条不动」）。
- **全量检查（`fullcheck.py`）的四态纪律**（改判定前必读）：`complete` / `incomplete` / `unknown` / `skipped`。① **不许把「不知道」说成「不完整」**——远端取不到、或旧包 `meta` 没有 `limits` / `options` 自述字段时一律 `unknown`，否则新版一上线就把所有历史包标成不完整，用户从此不信这个按钮；② 用户主动跳过的项（`--skip-details` / `--no-contents` / `--no-assets` / `--no-branches`）记 `skipped`，不算缺；③ 远端总数**拿到才算数**，`GraphQL` 失败时 `/issues` 只能记 `unknown`（其 REST 端点是游标分页，实测没有 `Link: rel="last"`），**禁止拿本地条数顶上**。
- **检查的比对基准是本地导出时的 tip**（`graph.refs.branches[默认分支]`），不是远端 HEAD：拿 HEAD 去比，远端每推一次本地就「少一堆文件」，那是假缺失。两套完整性分开算——**回溯完整性**（沿 `parents` 走，父提交在本地是否有真实记录，`stub` 占位不算）纯离线、不因远端前进而变红；**同步完整性**（远端当前状态 vs 本地包）才需要联网。
- 检查的日志行**每一行都以 `[检查]` 开头**（见 `fullcheck.render_text()`），`gui_core._CHECK_RE` 让它先于任何关键词规则判成 info：正文里是仓库名 / 文件路径 / 缺失 sha 等**上游可控文本**，让关键词去读正文就是 issue #28 的重演。
- **检查报告落在包里的 `log/` 子目录**（`log/full-check.json` / `log/full-check.md`），**不进 `data/`、也不散在包根**。不进 `data/` 是因为会牵动 `manifest.json`、`viewer/index.html` 的 script 顺序与 hub 统计口径，而内网查看器并不需要知道检查结果；不散在包根是因为那里是查看器入口，多两个文件会干扰用户拷包与目录对照。报告写盘包在 `cancel_blocked()` 里，与导出收尾同口径。
- **检查完成后的「两句话总结」只在 `fullcheck.brief()` 里生成**（同时写进报告的 `brief` 字段）：有漏时第一句说漏了什么、第二句说把哪个参数设到多少；没漏时一句话「全量检查通过，镜像已包含全部内容」。界面只按 `brief.level` 选提示条颜色（warn 黄 / info 蓝 / success 绿），**禁止在界面里另拼一份文案**。补拉参数用条目的 `fix_param` / `fix_value` 结构化字段拼，不许从中文 `hint` 里抠字。
- **检查不做补拉**：缺失项的修复交给下一次导出（增量导出会累积缓存）。AGENTS.md 已禁止在第二处再写下载口径，检查侧只判定、只出报告。
- 进度上报的三条硬约束（改任何 `progress()` 调用点前先核对）：
  1. **上报点必须在循环体内所有 `continue` 之后/之外**，绝不能被 `continue` 跳过——否则该轮 `done` 少记一次，阶段永远到不了 `total`（GUI 停在 N-1/N）。宁可把上报提到循环体开头（先上报、再做过滤与 `continue`）。
  2. **分子必须是「已处理条数」而非「成功条数」**：失败、跳过、命中缓存的条目都要 `+1`，且分母用**原始遍历条数**。用「去重后 / 成功数」当分子时，只要出现重复 sha、缺字段或失败，分子就永远小于分母。
  3. `make_throttle(step_pct)` **必须真正按 step_pct 节流**（档位 = `pct // step`）：契约若失效，传 5/50 会静默退化为 1% 刷屏。阶段首尾（`done<=0`、`done>=total`）始终放行。
- 查看器数据文件命名固定：`meta` / `prs` / `issues` / `commits` / `tags` / `releases` / `files` / `branches` / `graph`；新增数据集时须同步更新 `export.py` 的 `writes`、`manifest.json`、`viewer/index.html` 的 script 标签。
- **新增 `viewer/` 下的文件时，必须同步 `export.copy_viewer()` 的白名单**（`index.html` / `css/app.css` / `js/app.js` / `js/gitgraph.js`），否则导出包缺文件、内网打开直接报错（`build_exe.py` 整目录打包 `viewer/`，无需改）。分支树的布局算法放在 `viewer/js/gitgraph.js`，是**无 DOM 依赖的纯函数**（拓扑排序 / 泳道分配 / SVG 生成），须保持可在 Node 里直接单测；渲染拼接只写在 `app.js`。
- 分支树的观感约定（改样式时注意这几条联动，改一处要同步另一处）：① `gitgraph.js` 的 `ROW_H` 必须等于 css `.gitgraph-row` 的 `height`，且**分隔线只能用 `box-shadow` 不能用 `border`**——`border` 占掉 1px 内容高度会让相邻行 SVG 出现缝隙、竖线被截断成虚线；② 配色只在 css `.gg-c0..7` 里用 `--gg-c` / `--gg-bg` 定义一次，连线、圆点、标签都引用它，禁止各写一遍颜色；③ 跨泳道连线用三次贝塞尔曲线、同泳道用直线，控制点系数用 `TANGENT_K = 0.5523`（四分之一圆逼近值）且 `LANE_W≈ROW_H/2`，否则拐角发扁像折线；合并提交用更大的空心圆；④ **颜色跟「分支线」走、不跟泳道号**，并在**分支头处切换色号**（色号 0 固定给默认分支，其余 1..7 循环）；⑤ 泳道必须**回收复用**，保证「PR 拉出再合并回主干」只占 1 条泳道宽度。
- 分支树条数控制与「加载更多」：`buildRows` 的 `maxRows` **不传=默认 150、显式 0 或负数=不限**；渲染前必须**先做一趟全量布局拿 `laneCount`**，再按当前条数渲染并把 `laneCount` 传进去，否则追加后 `maxLane` 变大、已显示的行会整体右移（实测 `maxRows=5` 时 laneCount=2、全量=4）。改动行数相关逻辑后要复验「加载更多后首行宽度不变」。档位选择与加载更多都属**同页显示控制，不入 `navHistory`**。大列表性能瓶颈在 DOM 不在布局（3000 行布局仅 ~2ms、DOM 占 96%），故 `.gitgraph-row` 用 `content-visibility: auto` + `contain-intrinsic-size`（后者必给，否则滚动条乱跳）。
- 列表类「档位 + 加载更多」是共用模式，分支树与 Commit 页都按它实现：档位 `150/300/600/全部`（0=全部），每次追加 150；`state.<x>Limit` / `state.<x>Rows` 必须纳入 `snapshot`/`restore`；切换 ref / 视图要重置 `Rows` 回档位值。**搜索时一律不截断**（跨全量匹配并显示全部命中，隐藏档位与加载更多），否则用户要翻很多页才找得到。列表行都挂 `content-visibility: auto` + `contain-intrinsic-size`；不传 `contain-intrinsic-size` 会让滚动条乱跳。
- `data/*.js` 格式约定：`window.GH_DATA.<name>=<json>;`，JSON 中的 `</` 必须转义为 `<\/`，防止脚本注入。
- Token 只通过环境变量或 GUI 传入，**禁止写入导出包**；本机 GUI 缓存文件为 exe 同目录的 `gh_token_cache.json`，按**组合**保存（仓库 + 输出目录 + Token + 数量上限 + 选项），支持整体切换与旧版自动迁移。
- 组合（profile）读写约定：`PROFILE_FIELDS` / `DEFAULT_PROFILE` / `normalize_profile` / `migrate_v1` / `upsert_profile` 等都在 `gui_core.py`；控件 ↔ 组合的字段搬运只允许写在 `_apply_profile` / `_capture_profile` 两处；新增可保存字段时须同时更新 `PROFILE_FIELDS`、`DEFAULT_PROFILE`（给默认值）与 `migrate_v1` 的继承列表，否则旧缓存会被重置为默认值。Token 写控件统一走 `_set_token_field()`。
- 导出期间会锁定全部导出参数控件（见 `_set_profile_btns_state` 与 `self.param_widgets`）：因为工作线程结束时把**启动时的快照**写回磁盘，导出中被改动的控件会被静默吞掉。新增任何可编辑参数控件时，必须 `self.param_widgets.append(w)` 登记，否则用户能在导出中改它、改动却丢失。Fluent 控件的 `setEnabled(False)` 自带禁用外观，但仍要确认新增控件的禁用态**看得出差别**（历史上出现过「按钮禁用了却和可点状态长得一样」）。
- 界面观感的两条硬约束（改 `ui/` 前先读）：① 进度区「进度条 + 百分比 + 已完成阶段/总阶段 + 阶段内计数」四者**必须定宽**（见 `ui/theme.py` 的 `BAR_WIDTH` / `PCT_WIDTH` / `STAGES_WIDTH` / `COUNT_WIDTH`），**只有最后的说明列吃 stretch**，否则说明文本长短变化会把进度条推来推去；② 排版要**紧凑、首屏可见**：分组一律用无标题卡片 `SectionCard`（**不要**用带 48px 标题栏的 `HeaderCardWidget`，那会白吃一块高度），分组名走表单左侧的标签列，间距取 `ui/theme.py` 的令牌。**表单不再套滚动区**：卡片按自然高度直排，`SectionCard.bodyLayout` 与 `ExportPage.vBoxLayout` 都开 `QLayout.SizeConstraint.SetMinimumSize`，窗口最小高度由内容经 `ExportPage.contentMinimumSize()` 自动推导，因此窗口无法被拖到「压扁卡片」的尺寸（`window.py` **不许**再写死最小高度）。**不要**直接读 `window.minimumSizeHint()` 当内容最小尺寸：Qt 的布局尺寸延迟重算，父布局拿到的是子控件上一轮的值，`QStackedWidget` 还会自己缓存一层；必须走那个方法（自底向上逐层 invalidate+activate）。实测最小窗口 **913×735**（此前写死 880×620，620 往上那 115px 就是卡片会被压扁的区间），紧凑档 637。新增控件时若会撑高内容，必须同步确认最小高度仍能放进最小目标屏（紧凑档 637、常规档 735，最小目标屏 1366×768 的可用高度约 728）；放不进时优先收紧令牌（`COMPACT_*` 紧凑档），**不要**把滚动区加回来当主要浏览方式。量尺寸必须注册系统字体（offscreen 平台默认没字体目录、中文退化成方块，量出的宽度会偏小）。
- **顶部提示条只有一种观感，统一走 `ui/widgets.NoticeBar`**（导出的完成/失败/中断、日志「已复制/为空」、检查结果全在内）：`NoticeBar.show(level, 标题, 正文, parent=…, duration=…, actions=[(文字, 槽), …])`，`duration=-1` 表示常驻到用户手动关闭。**禁止**在 `ui/` 里再直接调 qfluentwidgets 的 `InfoBar.info/success/warning/error`（它按「字符数」估宽、中英混排必定低估，长句会折成比窗口还宽的一条；`tests/test_notice_bar.py` 的 `test_window_only_uses_notice_bar` 守着这条）。卡片宽度=内容宽、位置=顶部居中堆叠，**位置必须在宽度变化后重算**：`InfoBarManager.add()` 只在 show 那一刻定位一次，而卡片要等按钮挂上才知道最终宽度 —— `_apply_shape()` 末尾的 `_reposition()` 就是补这一步，删掉它长文案右侧会越界（实测 913 宽窗口溢出 127px）。操作按钮要在 `show()` 之前建好，否则卡片会「先窄后宽」。
- GUI 工作线程的异常处理必须**兜住 `BaseException`**（不能只 `except Exception`）：`export()` 参数校验失败时走 `sys.exit()`，抛的是 `SystemExit`（`BaseException` 子类），漏接会让 `__DONE__` / `__FAIL__` 都不入队 → 界面永久停在「导出中…」、全部控件禁用，只能重启。`__FAIL__` 与 `__DONE__` 两个分支必须恢复同一组控件（含「打开输出目录」）。
- 日志分级与提示的约定（改 `LogPanel` / `_poll` 前先读）：级别判定只在 `gui_core.classify_log_line()` 里，配色只在 `ui/theme.LOG_COLORS` 里，界面不得另写一套。① **每一行都要显式着色（含 info）**：`QTextDocument` 新插入的文本会继承前一字符的格式，只给有色行上色会让错误红串到后面所有行；用空格式重置又会变纯黑、深色主题下看不见；② 主题变化（手动切换与 `Theme.AUTO` 跟随系统两条路径）都必须 `LogPanel.refresh_colors()`，否则深色底上留着浅色字；③ `LogPanel._trim()` 裁掉头部行时**必须同步平移 `_spans`**，否则重刷颜色会错位；④ 失败摘要用 `gui_core.summarize_failure()` 且只取**本轮**日志（`_run_log` 每轮 `_start()` 重置），`__FAIL__` 的 `InfoBar.error` 用 `duration=-1` 常驻，`__DONE__` 的 `InfoBar.success` 附「打开输出目录」；⑤ **级别只看行首语义标记，禁止「整行含关键词」兜底**：曾经用 `"失败" in text` 兜底，结果统计行（`正文图片: … 失败/跳过 0`）、commit message / PR 标题 / issue 标题里带「失败」二字全被标红，红不红取决于上游仓库文案（issue #28）。**这条纪律对所有级别成立**——`"已保存" in text` 这类成功判定同样会误伤：进度行 note 里就是 commit 首行，`fix:… 导出完成后恢复` 会被判成成功绿（用户截图反馈）。因此：① **进度行最先判且一律 info**——`progress()` 的行形如 `  {阶段} [n/m p%] · {note}`，note 里是 commit 首行 / PR 标题 / tag / 文件路径等**上游可控文本**，用 `_PROGRESS_RE` 结构匹配认出来后直接返回，任何关键词规则都不许读 note；**`[检查]` 行紧随其后**（`_CHECK_RE`），全量检查的每一行都以它开头、正文同样是仓库名 / 路径 / 缺失 sha 这类上游文本，必须让它先于任何关键词规则生效；进度行的 `（失败）` 只是过程提示，实质信息在紧跟的 `[warn] 读取 … 失败: {e}` 行；② 真失败都带固定标记：error 前缀 `[错误]` / `[失败]` / `错误：` / `错误:`（`export.py` 参数校验用半角）/ `导出失败` / `Traceback`，外加 traceback 续行 `File "` 与 `XxxError:`；③ `[warn]`（24 处，其中 16 处 `[warn] … 失败: {e}`）属于**可继续的降级**，判定必须排在缓存/成功规则**之前**；④ **组合名是用户可控的**，名叫「失败试验」的组合保存成功也不能红，缓存写盘失败要用 `_CACHE_FAIL_RE` 锚定 `组合「…」保存失败：` 而不是子串；成功判定用行首 `_SUCCESS_PREFIXES`（重命名语序相反，单独一条 `_RENAME_RE`）。`tests/test_log_levels.py` 守这些，改判定顺序前先跑它。
- 键盘 / Tab / 右键菜单的约定（PR3）：① Tab 顺序必须写在 `ExportPage._setup_tab_order()` 里**显式**排队，Qt 默认按控件**创建顺序**走，会「先跳日志框再跳回按钮」；末尾要 `setTabOrder(order[-1], order[0])` 闭环，否则焦点链挂到内部子部件（实测跳到页面容器 `QWidget`）后焦点丢失。② 焦点链含控件内部子部件（`qt_scrollarea_viewport` 等），测试只能验「关心控件的相对顺序」，**不要**断言「下一个就是某某」。③ 快捷键 `Enter` 导出、`Ctrl+Shift+L` 清日志，一律 `QShortcut` + `WidgetWithChildrenShortcut` 绑在窗口上，**不注册全局热键**；清日志不用 `Ctrl+L`（输入框里那是「选中行」语义）。④ 日志右键菜单项由 `LogPanel` 抛信号（`copyRequested` / `saveRequested` / `clearRequested`），**面板不碰文件系统**，写盘与提示都在控制器。⑤ 空闲文案分两句（`ExportPage.IDLE_TEXT` / `IDLE_NO_PROFILE_TEXT`），删除最后一个组合、清除缓存后必须切回「还没有组合」。
- **中断导出**的约定（改 `check_cancel` / `_stop` / `__STOPPED__` 前必读，这几条都踩过）：
  1. **取消异常 `ExportCancelled` 必须继承 `BaseException`，不能是 `Exception` 子类**。`export.py` 里有 25 处 `except Exception`（图片下载、release compare、PR 详情、分支 diff 全在内），继承 `Exception` 会被它们吞成一条 `[warn]` 然后继续跑——用户点了中断、进度条却不停。改这里时先跑 `tests/test_export_cancel.py` 的 `test_not_exception_so_local_handlers_cannot_swallow`。
  2. **检查点必须放在循环体内所有 `continue` 之前**，与进度上报同一条纪律（上报点被 `continue` 跳过会让阶段到不了 total，检查点被跳过会让该阶段不可中断）。
  3. **长等待一律走 `_sleep()`，禁止直接 `time.sleep`**：限流等待最长 90s，不切片就等于这 90s 内按钮没反应。
  4. **「写出数据 + manifest + 总览登记」是静默区**（`cancel_blocked()`），中途断开会留下「部分 js 是新的、部分还是旧的」混合包。以后新增任何收尾写盘步骤，都必须一并包进这个 `cancel_blocked` 里。
  5. 工作线程里的 `except ExportCancelled` **必须排在 `except BaseException` 之前**，否则中断会走成 `__FAIL__`：界面弹「导出失败」并把 traceback 打一屏。
  6. 中断按钮**等第一条 `__PROGRESS__` 到达才启用**：`export()` 入口会调 `reset_cancel()` 清掉过期请求，更早点的中断会被静默清掉、按钮却已显示可点。
  7. **在途请求必须可放弃**：`urlopen` 与 `resp.read()` 的阻塞在 C 层 recv 里，从别的线程打断不了（Windows 上 `shutdown` / `close` / 事后 `settimeout` / `SO_LINGER` / `detach` 实测全部无效；`ctypes closesocket(fd)` 虽有效但会让 fd 复用后误关别的连接，**禁止使用**）。因此所有网络调用必须走 `_io_call()`：IO 在 daemon 子线程里跑，主线程按 `CANCEL_SLICE` 可放弃地等，命中中断立刻抛。实测置位到返回 **30~200ms**。新增任何网络调用时也必须包这一层，否则那一步会退化成「等满 timeout 才响应」。
  8. 子线程只做「拿字节/拿 JSON」，落盘永远在主线程：主线程放弃后结果直接丢弃，不会出现「中断后还往输出目录写东西」（导出全程只有一个写者）。
  9. 放弃的是**客户端等待**，请求收不回来：GitHub 那边照样处理、照样扣配额。别把它当成省配额的手段。
  10. 中断**不写组合快照**、**不参与失败摘要**、**不触发完成提示**；三选一终止行（`__DONE__` / `__STOPPED__` / `__FAIL__`）恢复**同一组**控件。
- 焦点可见性（PR3 补充修）：**qfluentwidgets 的 `CheckBox.paintEvent()` 不画 hasFocus**，用 Tab 走到勾选框时屏幕上毫无变化、用户不知道焦点在哪。所有勾选框必须用 `ui.widgets.FocusCheckBox`（基类画完后再补一圈**虚线**焦点环，颜色取 `theme.FOCUS_RING_COLOR` 的浅/深两套）。**不要**用「改填充色」表达焦点——勾选框的填充色已经承载「勾选 / 未勾选」语义，会混淆。
- **主题必须先应用、再写第一条日志**：`LogPanel` 逐行按「写入当时」的主题取色。`MainWindow.__init__` 里 `theme_manager.apply_theme()` 必须排在 `_load_defaults()` / `_append_log()` **之前**，否则启动那几行（`Mirror_export` / 说明 / 分隔线）会用默认配色写死——深色主题下就是黑字黑底、几乎看不见（实测 bug）。
- 缓存写盘结果必须**如实反馈**：`save_cache()` 返回 bool，调用方（`upsert_profile` 等）据此抛错或提示，**禁止**在写盘失败时仍打印「已保存」——程序放在 Program Files / 只读 U 盘 / 磁盘满时用户会以为参数已持久化，重启后全部丢失。
- `gui_core.normalize_profile` 对**每个字段**都要类型防御（含 `name` 用 `str()` 兜底）：`load_cache` 的 `except` 会把整个缓存文件隔离成 `.bad`，一个脏字段就足以让用户看到「0 个组合」且不知原因。
- 「清除缓存」等提示语承诺清空的范围，实现必须一致（清完后调 `_apply_profile(dict(DEFAULT_PROFILE, name=""))` 让控件真正归位），否则界面留着旧值、用户点导出会拿残留参数跑一次。
- 增量导出是默认行为：Commit 按 sha 无限累积、PR/Issue 按 `updated_at` 判断是否复用详情、文件内容与图片按 blob sha 判断变化；改增量逻辑时不得静默丢弃历史缓存。**「失败 ≠ 空结果」是硬约束**：抓取失败或超出预算的条目**不得**写成确定的空结果（commit 不带 `files` 键；PR/Issue 不带 `files_fetched` / `comments_fetched` 标记），否则一次网络抖动或一次 `--skip-details` 会被永久固化成「已完成」，之后调大 `--max-commit-diffs` 也补不回来。新增可增量复用的字段时，必须同时提供「已确认抓到」的成功标记。
- 请求失败不得被当成空数据写出：`/branches` 等列表请求失败时**沿用上一轮快照**（分支是快照语义，清空会连带摧毁缓存），并在 `meta.file_stats.branches_stale` 标注本轮未刷新。
- 跨轮派生字段不得依赖缓存命中分支：`related_pr_nums` 这类「只由本轮已拿到的数据派生」的字段，必须在复用判断**之前**无条件计算，否则命中缓存时会缺失该字段、后续回填段把 `related_prs` 覆盖成空值，静默丢数据。改 Release 对比段时注意这条。
- `meta.image_map` 必须**跨轮合并**（新结果优先，并剔除目标文件已不存在的悬空项），不得整块覆盖：第二轮带 `--no-assets`、或本轮图片 URL 集合为空时，`assets/externals` 里已下载的图片仍要被查看器正确引用，否则正文图全部裂图。`--full` 全量导出不继承旧映射。
- 分支（branches）语义与其他数据相反：**分支列表是快照**，上游删掉的分支本包不再保留（只读镜像：GitHub 上删了就看不到了）；已抓到的 commit 节点仍在 `commits.js` 中累积。分支条目复用判据必须包含**主干 tip**（`compare.base_sha == main_tip`）：`ahead_by`/`behind_by` 是相对主干算的，主干前进后旧值就错了；旧缓存没有 `base_sha` 时视为不匹配、宁可重拉一次 compare。tip 已包含于主干历史的分支（纯落后）**不发 compare 请求**，`behind_by` 本地按祖先集合计算，历史不完整时标 `behind_approx` —— 该字段**前端必须消费**（显示「约 N」+「历史不完整，落后条数为近似下界」提示），否则用户会把下界当精确值（真实落后可能几千条）。
- `--max-branch-commits` 主动裁剪时**必须置 `truncated`**（判据：`total > len(keep)`），不能只反映「compare 单次返回上限」；否则用户看到被裁后的条数却没有任何「已截断」提示。前端应显示 `N / total`。`graph.truncated` 由 `cmp_block.truncated` 派生，会自动同步。
- 分支独有 commit 的逐条 diff 走 `--max-branch-diffs`（默认 30，0=不拉；`--skip-details` 强制为 0）：只为非 stub 节点拉取，按 `author_date` 新→旧排序以保证预算优先给最近提交；命中上一轮 `graph` 节点缓存的**不消耗预算**。预算耗尽后剩余节点只保留骨架（图上不断链），不报错。
- 查看器查提交一律走 `commitPool()` / `findCommitAnywhere()`（主干 → graph → PR 内 → Release compare 按 sha 去重合并），**禁止再写只查 `D.commits` 的查找**：分支独有提交与未合并 PR 的提交不在 `commits.js` 里，只查主干会让它们点开报「未找到」。Commit 页的 ref 切换（`commitRefs` / `commitsForRef`）从 `graph.refs` 取选项、沿 `parents` 回溯（需带环状保护），无 `graph.js` 的旧包要退回平铺列表。**「可点」判定也要走池**（Release 详情、分支详情、分支树行都用 `findCommitAnywhere`）；但 **stub 节点虽在池中也必须排除**（`!cell.stub`），否则点进去是空提交页。
- `http_get` 的错误处理：**任何会 `continue` 重试的分支都必须先更新 `last_err`**，否则重试耗尽时报错是 `请求失败 <url>: None`，用户无从判断原因。致命错误与重试耗尽**两条出口**都要附可操作提示（401/403/404/5xx 分别说明 Token/权限/资源/服务端）。禁止只在内层分支写 hint、却让外层兜底路径裸插值 `last_err`。
- **重试必须覆盖传输层中断，不只是 HTTP 状态码**（`http_get` 与 `graphql_post` 都适用，改这里前必读）：`http.client.IncompleteRead` 的继承链是 `IncompleteRead → HTTPException → Exception`，**既不是 `HTTPError`、也不是 `URLError`、更不是 `OSError`**。以前只接后两者，于是「响应正文没读完」（弱网、大响应、连接被中途切断）会**一次都不重试**直接冒泡，把整轮导出打死在实际是临时故障的地方（现场实测：拉 PR 列表时 `IncompleteRead(725407 bytes read, 58291 more expected)`，导出停在「拉取 pull requests ...」）。同类还有 `RemoteDisconnected` / `BadStatusLine` / `LineTooLong` / `NotConnected` / 超时。因此两个函数都有 `except (http.client.HTTPException, OSError)` 分支。
- **网络层三条纪律（PR-1 引入，改 `_fetch_once` / `_POOL_HOSTS` / `_rate_limit_wait` 前必读）**：
  1. **新增网络调用一律走 `_fetch_once`**（或 `fetch_image_bytes`）：只有经过它才能吃到 gzip 与连接池。直接 `urllib.request.urlopen` 会绕过两者，且不报错。
  2. **`_POOL_HOSTS` 是硬边界**：往里面加 host 前必须确认它**不会重定向**。`http.client` 不跟随重定向，实测 `github.com/{owner}/{repo}/raw/...` 返回 302 + 空 body（urlopen 会自动跟到 `raw.githubusercontent.com`）。图片走的正是这类地址，进池等于静默拿到空文件。
  3. **限流等待一律走 `_rate_limit_wait`**，禁止各处自己读 `X-RateLimit-Reset`：官方是三段式（`Retry-After` → `remaining==0`+`Reset` → ≥60s），只做第二段会让「只带 Retry-After 的 403」走不到等待分支、直接打死整轮。且**权限 403 与限流 403 响应头完全一样**，第 3 段必须先读正文用 `_looks_like_rate_limit()` 确认，否则一次「Token 没权限」会白等 3×60s。
- **gzip 的解压点有三个，缺一不可**：`http_get` 成功路径、`http_get` **错误路径**（`HTTPError` 的 body 同样是 gzip 的，漏了会让错误提示变一片乱码）、`graphql_post`。**图片下载刻意不加**：`_fetch_image_once` 按 `Content-Length` 判 `max_bytes`，压缩长度与解压后不是一回事，加了会让「2MB 上限」语义错乱。响应头一律用 `_header_get` 取（大小写无关），不要写 `headers.get("Content-Encoding")`——键名大小写由服务端决定。
- **并发纪律（PR-2 引入，改 `parallel_map` / `PARALLEL_WORKERS` / `PARALLEL_RATE` 前必读）**：
  1. **并发只在 `parallel_map` 里实现一次**，三段业务循环（Commit diff / 文件内容 / 图片）共用。**禁止各处自己 `ThreadPoolExecutor`**——每处各写一份，限速与中断语义必然分叉。
  2. **裸并发会比串行更慢**（实测：第一轮 4 路快 20 倍，第二轮 4 路慢 2.4 倍，差别只在触发了 429）。所以「有界并发 + 全局令牌桶 + 429 全局降速」三件缺一不可，`_RateGate.pause()` 必须让**整个池子**一起停，不是各自退避。
  3. **改造形态固定为「串行分拣 → 并行取数 → 串行组装/落盘」**，顺序不能颠倒。串行分拣那一步要负责：定分母、命中缓存先结算、**消耗 `diff_budget`**。预算若在并发里自增会超发（一次导出多拉几十条 diff，浪费配额且用户无感知）。
  4. **落盘永远在主线程**（`on_done` 里写）。子线程写文件会在中断时留下半个文件，也会让 `assets/.index.json` 与磁盘实际文件对不上。
  5. **命中缓存的条目要原样返回旧对象，不能重建**。重建走 `map_commit()` 会把 `files` 默认成 `[]`，于是「有 diff 但文件列表恰好为空」被改写成「没抓过」，下一轮重复下载。
  6. **中断必须仍是「200ms 内停」**：主线程自己消费结果队列、每轮查中断，命中即抛不等在途 worker。`PARALLEL_WORKERS <= 1` 时退化成串行语义，调用方不写两条路径。
- **`download_repo_images` 的索引起手必须是 `load_asset_index(out)`**，不能只 `dict(prev_index or {})`：`finally` 会把这个 dict 整个写回 `.index.json`，调用方没传 `prev_index` 时上一轮记录会被全部抹掉，那些图明明还在 assets 里却要重下。中断 → 再导出最容易踩到。
- **该分支的顺序不能动**：`HTTPError` 是 `URLError` 子类、`URLError` 是 `OSError` 子类。新分支必须排在 `HTTPError` / `URLError` **之后**，否则限流等待（403/429 + `X-RateLimit-Reset`）和 401/403/404 的 `_http_error_hint` 提示全废，且不会有任何报错——属于静默回归。`tests/test_http_retry.py` 的 `BranchOrderTest` 守着这条。
- 传输层异常的日志用 `[warn]` 打一行「第 N/M 次，重试」再退避，**不要**用 `[错误]`：它属于可继续的降级，且 `[warn]` 前缀在 `gui_core` 里已被判为 warn 级，不会升级成红色报错。
- 判断 PR 是否已合并**只能看 `merged_at`**，不能用 `state == "closed"` 推断（closed 可能是直接关闭未合并）。`map_pr` 里曾出现 `... or state == "closed" and False` 这类恒假死代码，看着像处理了 closed 实则无效——清理死代码时优先删掉而不是留着。
- README 的默认值必须与实现一致：**CLI 与 GUI 的默认数不同**（GUI 80 PR/80 Issue/100 Commit/50 Tag；CLI `--max-prs/--max-issues/--max-tags` 默认 0=全部、`--max-commits 100`）。改默认值时同时改 README 的「限制」表，别只改代码。
- `commitPool()` 合并时**非 stub 必须优先于 stub**：stub 是「历史未导出」的占位（message/parents 皆空），若它先占住 sha，后面 release compare 里的真实记录会被 Map 去重丢掉 → 老 tag 的提交列表 0 条、详情页空标题。导出侧也要配合：`_add_stub` **不得覆盖已有真实记录的 sha**（release compare 的 commits 不进 `graph.nodes`，必须单独收集 `release_known` 再判断）。
- release compare 的 commit 条目**必须带 `parents`**（与分支 compare 同口径）：查看器 `reachableSet()` 沿 parents 回溯，缺该字段会让可达集合在此断链，版本对比的落后条数/分叉点失真、Commit 页切到该 tag 看不到更早历史。
- `asset_rel()` **禁止用 `lstrip("./")`**：它按字符集剥离会把 `.github/banner.png` 变成 `github/banner.png`，而查看器 `mdSrc` 兜底只去掉真正的 `./` 前缀，仍去找 `assets/.github/banner.png` → 内网裂图。只能剥真正的 `./` 前缀与开头 `/`。
- 分支树的 `overflow`（「可横向滚动」提示）按**整行泳道数** `laneCount` 判定，不能只看本行提交所在的 `lane`：某行活跃泳道可能比提交自身更靠右，只看 lane 会漏报。
- 预计算文件差异（`precomputedFiles`）比对 ref 时**必须同时比 type**（用 `refKey`，如 `branch:main` / `tag:main`）：仓库里可能同名分支与标签，只比 `name` 会把「默认分支→某分支」的差异当成「同名 tag→某分支」展示，起点对象不同、增删会误导。
- 版本对比页与分支树同样必须**接入全局搜索**（`state.search`）：搜索时跨全量匹配、不截断、隐藏档位与「加载更多」，与 Commit 页口径一致。
- 二进制扩展名见 `export.BINARY_EXT`；单文件正文默认上限 400KB；图片下载上限 2MB（树内图与 PR/Issue/Release 正文外链图共用）。正文外链图落在 `assets/externals/`，URL→本地路径映射写在 `meta.image_map`。调整这些限制时同步更新 README 与 ARCHITECTURE。
- 查看器 XSS 边界：所有从 GitHub 拉取的 HTML/文本在渲染前必须 `esc()`、经受控的 `processRichHtml()`、或对 `href`/`src` 用 `safeUrl()` 判定后再拼装；禁止把未转义的 API 字段直接 `innerHTML`。**正文里的原始 HTML 一律先过 `sanitizeHtml()` 白名单**（`viewer/js/app.js` 顶部）：只保留排版类标签与安全属性，丢弃全部 `on*` 事件属性、`style` 属性，以及 `javascript:` / `vbscript:` / `data:` / `blob:` / `file:` 协议。`SAFE_ATTRS` **不含 `id` / `name`**（正文节点不得冒用页面自身控件的标识）。新增可渲染标签或属性时必须同时加进 `SAFE_TAGS` / `SAFE_ATTRS` 白名单，**禁止**退回「黑名单只删 script/iframe」的写法。**markdown 链接（`mdInline()` 的 markdown / autolink / 裸 URL 三条路径）统一走 `mdLink()` 出口并过 `safeUrl()`**，不合法时不生成 `<a>`、只留已转义文本——`esc()` 只转义 `& < > "`，挡不住 `javascript:` 等协议。右键开图等 `window.open` 出口同样必须校验协议（只放行 http(s)/file）。`labelHtml()` 的颜色值会直接拼进 `style` 且**不经** `sanitizeHtml()`，必须校验 `^[0-9a-fA-F]{6}$`。
- 版本对比（`renderCompare`）用**可达集合差**（`reachableSet` 沿 `parents` 回溯 + `compareResult` 求集合差），**禁止退回按 `commits.js` 数组下标切片**——分支独有提交不在 `commits.js` 里，切片只能近似主干、对分支完全错误。文件差异**只显示导出时预计算好的**（`branches[].compare` / `releases[].compare`），且**方向相反时故意不展示**（增删对调会误导）；改这里时不要"顺手"把反向也算上。

### 多仓库总览（hub）
- 总览页在 `viewer/hub/`（`index.html` / `hub.css` / `hub.js`），**只在传 `--hub-root` 时**由 `export.write_hub_root()` 铺到输出目录的父目录。不传该参数时导出行为与改动前一致，**不得**让它去碰任何上级目录。
- **统计必须前端现算，禁止预生成摘要文件**：某个仓库的 `data/*.js` 被单独更新时总览 HTML 不会重写，只有现算才是当前值。为此也不要在 `data/` 下新增 `hub.js` 一类摘要。
- **口径必须与项目页一致**（改一处必须同步另一处，否则同一仓库在两页上数字不同）：① 时间分桶固定**北京时间 UTC+8**（两边各有一份 `TZ_OFFSET_MS`，改常量必须两边一起改）；② 打开中的 PR = `state === "open" && !merged`，Issue = `state === "open"`，**draft 不排除**；③ 贡献墙逐日来源同 `getActivityIndex()`，Tag 日期按「同名 Release → 指向的 commit」回退，都取不到就不计入并显示「另有 N 个 Tag 日期未知」；④ 跨仓库查 tag 指向的 commit 用**全局 sha 索引**，不逐仓库查。
- **`file://` 的硬边界**（均已实测，别试回头路）：`fetch` 读本地 JSON 会被拒；ES module 动态 `import()` 失败；跨文件 iframe 的 `contentDocument` 为 **null**（外层读不到也改不了项目页状态，只能靠 URL 传参 + 重建 iframe）；父子页 `postMessage` 双向可用；**Windows 目录联接/符号链接不被跟随**（项目包必须是真实目录）。
- 引用项目包路径时**必须逐段 `encodeURIComponent`**：`encodeURI` 对空格与 `#` 会静默失败（`#` 之后被当 fragment），失败只体现在 `onerror`。
- **加载一个 `data/*.js` 后必须立刻取快照并清空 `window.GH_DATA[name]`**：下一个文件会覆盖同名全局键，不立刻取会拿到别的仓库的数据。
- 两阶段加载：阶段一 `meta/prs/issues`，阶段二 `commits/tags/releases`。阶段二未完成时相关数字必须显示 `…` 而不是 `0`——显示 0 会被误读成「该仓库确实没有提交」。
- 项目页的受控参数（`?embed=1` / `?view=` / `?num=`）由 `viewer/js/app.js` 消费，**不带参数时行为必须与改动前完全一致**；`view` 只认白名单，非法值退回 `overview`；`num` 的语义随视图而定（PR/Issue 编号、Commit sha、Release/Branch 名称）。改这块要复验「无参数打开逐像素不变」。
- `repos.js` **必须「读旧 → 追加 → 原子替换」**（`tmp` + `os.replace`），整块重写会抹掉之前登记的项目；已存在的项不重复追加。读取时匹配 `window.GH_HUB.order` 要**允许等号两侧有空白**——写出的文件是 `window.GH_HUB.order = [`，按无空格精确匹配会让第二次导出读不回清单（单测抓到过）。
- `index.html` 与 `_hub/*.css|js` **只在版本戳不符时写入**（`_hub/version.json` 记 `HUB_ASSET_VERSION`）：同版本重跑导出不冲掉用户手改的入口页，版本升级后才覆盖。**改 `viewer/hub/` 下任何文件、或改变入口页的引用结构时，必须把 `export.HUB_ASSET_VERSION` 加一**——否则老目录永远不更新，「界面改了但用户看到的还是旧版」就是这么来的（实测踩过：入口页停在旧版本、新铺的 app.css 无人引用）。想强行重置：删掉 `_hub/version.json` 再导出。
- `--hub-root` **必须在任何网络请求之前校验**（必须是 `--out` 的上级目录）：参数写错却先跑完半小时的拉取再报错，用户会白等一轮。
- 新增 `viewer/hub/` 下的文件时**必须同步 `copy_viewer()` 的白名单与 `HUB_VIEWER_FILES`**，否则导出包缺文件、总览页打不开。`write_hub_root()` **只遍历 `HUB_VIEWER_FILES`**，不要再在函数里硬编码文件名——两处写必然分叉（单测 `test_all_hub_viewer_files_copied` / `test_each_hub_viewer_file_is_required` 守着这条）。
- GUI 的「同时更新总览库」勾选框（`page.hub_check`）用**输出目录的上一层**作为 `--hub-root`，需要登记进 `self.param_widgets`（导出期间锁定）与 `ExportPage._setup_tab_order()`（Tab 链）。组合字段名是 `hub`，新增/改动时要同时更新 `PROFILE_FIELDS`、`DEFAULT_PROFILE`、`normalize_profile` 的布尔分支、`migrate_v1` 继承列表，以及 `_apply_profile` / `_capture_profile` 两处搬运——漏掉任何一处都会让切组合时该勾选被静默重置。
- 总览页**必须加载项目页的 `app.css`**（`index.html` 先引 `_hub/app.css` 再引 `_hub/hub.css`），**禁止在 `hub.css` 里重写项目页已有的尺寸/字号/间距**。曾经在 `hub.css` 里另抄一份，抄成了 `h1` 20px/600、`.cw-cell` 10px，与项目页（24px/400、16px）差一圈，肉眼立刻看得出。`hub.css` 只放项目页没有的东西：两层侧栏、嵌入布局、仓库表、贡献墙汇总行。新增需要的样式前先确认 `app.css` 里没有。
- 贡献墙格子**必须用 `<div>`**（`app.css` 的 `.cw-cell` 按块级元素设计）。用 `<span>` 时宽高不生效、格子会挤成一团。结构也与项目页对齐：`contrib-months` / `contrib-dow` / `contrib-week` / `contrib-legend` / `cw-summary`。
- 表格类组件里，**表头与数据必须使用同一种对齐**：数值列 `th` 和 `td` 都要带同一个类（仓库表用 `.num`），否则「表头左对齐、数字右对齐」看起来就是纵列歪的（用户反馈过）。
- 仓库表的列宽布局（改之前先读）：`table-layout: fixed` + 两侧定宽（`.repo-col` 26% / `.time-col` 19%）+ 中间 `calc(55% / 7)` 等分。计数列等宽居中、表头与数字同一条中心线。最小列宽由**最长的表头**决定（`Issue(open)` 实测 57.7px + 内边距 28 = 86px），低于它表头会被挤断。窄屏 <900px 退回 `auto` 布局并给 `min-width: 86px`，宁可不等宽也不裁字。**不要用内容自适应来定列宽**：位数变化会让列宽跳动，「每列等宽、中心对齐」的观感立刻消失。
- 「选项」行现有 5 个勾选框，行内间距取 `theme.OPTIONS_ROW_SPACING`（12px，不再是行内写死的 18px）。实测最窄 913 下仍余 244px、最小高度不变（735 / 637）；**再加勾选框前必须先量**，别把这一行撑到换行——换行会直接顶高最小高度，进而挤不进 1366×768 的可用高度 728。
- `tests/` 是本项目唯一的自动化测试目录（标准库 `unittest`，不联网）。改 `write_hub_root` / `read_hub_order` / `--hub-root` 校验，或改任何增量复用判据（`comment_reuse_ok` / `pr_reuse_ok` / `issue_reuse_ok`）后，必须跑一遍全量测试。
- **跑测试必须用能直接执行的解释器路径**（本机实测，写进文档是为了别再有人照抄一条跑不通的命令）：
  - ✅ 推荐：`& 'D:\ENGINEERING\Python\_dsh_probe2.exe' -m unittest discover -s tests`
  - ⚠️ `python`（PATH 里指向 `D:\ENGINEERING\Python\python.exe`）**在本机 PowerShell 里跑不了**，报 `请求的操作需要提升 (os error 740)`——它是需要提权的启动器。文档里的 `python …` 示例在别的机器上通常没问题，本机请改用上面那条。
  - ❌ **禁止用 `python3`**：本机它命中 Windows Store 占位程序，**静默失败、退出码 0、零输出**，看起来像"测试全过了"，实际一个都没跑（实测踩过）。
  - 需要绝对稳妥时，先 `& <解释器> -c "import sys; print(sys.executable, sys.version)"` 确认能跑再继续。
- 修改或新增算法/数据结构前，必须先阅读 ARCHITECTURE.md，确认数据流和调用链。
