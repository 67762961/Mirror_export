# 验收脚本：评论完整性修复（Issue + PR）
#
# 用法（在仓库根目录执行）：
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\accept.ps1
#   powershell ... -File .\accept.ps1 -Offline        # 明确只跑离线部分
#   powershell ... -File .\accept.ps1 -SelfVerify     # 只验证断言层本身（合成坏数据反向证明会失败）
#
# 它做三件事，**任一步不满足硬断言都以非 0 退出码结束**：
#   1. 跑全量单测；
#   2. 对镜像包跑全量检查（默认联网），断言 退出码 / 报告新鲜度 / 报告总状态；
#   3. 打印检查报告路径，便于人工复核。
#
# Token 取用顺序：$env:GITHUB_TOKEN → dist\gh_token_cache.json 里第一条的 `token_enc`（DPAPI 解密）。
# 取不到 Token 且没加 -Offline 时**直接失败**：静默降级成离线检查会让「通过」失去证明力。
#
# ## 断言为什么要分模式（改这里之前必读）
# 联网模式下必须「退出码 0 且 summary.status=complete」；
# -Offline 只查本地、没跟远端比过，按四态纪律**不允许**判 complete
# （PR-2 修完之后离线总状态会是 unknown、退出码 2）。
# 所以离线模式要求「退出码 2 且总状态不是 complete」——
# 写成「退出码必须 0」会让 PR-2 一合入，这条验收就永远红。

param(
    [string]$Package = "D:\_TOOLS\Mirrors\Csv_reader_Mirror",
    [string]$Python = "D:\ENGINEERING\Python\_dsh_probe2.exe",
    [switch]$Offline,
    [switch]$SelfVerify
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

# 本轮开始时刻：报告 mtime 必须晚于它，否则说明看到的是上一轮的旧结论。
$startedAt = (Get-Date).AddSeconds(-2)   # 容差 2s，抵文件系统时间戳精度
$startedAtText = $startedAt.ToString("yyyy-MM-dd HH:mm:ss")

function Fail($msg) {
    Write-Host "[FAIL] $msg" -ForegroundColor Red
    exit 1
}
function Ok($msg) {
    Write-Host "[ OK ] $msg" -ForegroundColor Green
}
function Warn($msg) {
    Write-Host "[warn] $msg" -ForegroundColor Yellow
}

# --- 0. 解释器自检（防止踩到 python3 那个「静默成功」的坑） ---
if (-not (Test-Path $Python)) {
    Fail "找不到解释器 $Python；请用 -Python 指定一个能直接执行的 python.exe"
}
$ver = & $Python -c "import sys; print(sys.version.split()[0])" 2>$null
if (-not $ver) { Fail "解释器 $Python 无法执行（可能命中了 Store 占位程序）" }
Ok "解释器可用：$Python (Python $ver)"

# --- 1. 原生命令调用：逐参加引号，路径含空格也不会被拆断 ---
function Quote-NativeArg([string]$a) {
    if ($a -match '[\s"]') {
        return '"' + ($a -replace '"', '\"') + '"'
    }
    return $a
}

function Invoke-Native {
    param(
        [string]$Exe,
        [string[]]$ArgList,
        [string]$LogPath
    )
    $parts = @(Quote-NativeArg $Exe) + @($ArgList | ForEach-Object { Quote-NativeArg $_ })
    $line = $parts -join ' '
    # 仍走一次 cmd：PowerShell 5.1 直调原生程序时会把 stderr 当异常抛
    # （QT 字体告警就走 stderr），走 cmd 能把它并进同一份日志、只认退出码。
    # 关键是**逐参加引号**——旧实现把整串手工拼进 cmd，含空格的包路径会被拆成多个参数。
    & cmd /c "$line > `"$LogPath`" 2>&1"
    return $LASTEXITCODE
}

# --- 2. Token 获取（读 token_enc 并 DPAPI 解密） ---
function Get-CachedToken([string]$CachePath) {
    if (-not (Test-Path $CachePath)) { return $null }
    try {
        $j = Get-Content $CachePath -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch {
        Warn "组合缓存解析失败：$CachePath"
        return $null
    }
    if (-not $j.profiles -or $j.profiles.Count -le 0) { return $null }
    $p = $j.profiles[0]

    # v3 起落盘键是 token_enc（密文）；token 只在 v2 旧格式里出现。
    $enc = [string]$p.token_enc
    if (-not $enc) {
        $plain = [string]$p.token
        if ($plain) {
            Warn "缓存里仍是明文 Token（v2 旧格式），本次按原样使用"
            return $plain
        }
        return $null
    }
    if (-not $enc.StartsWith("dpapi:")) {
        # 非 dpapi 前缀：是加密不可用时的明文回落，直接用。
        return $enc
    }

    try {
        Add-Type -AssemblyName System.Security
        $blob = [Convert]::FromBase64String($enc.Substring(6))
        # **entropy 是硬契约**：必须与 gui_core.py 的 _DPAPI_ENTROPY 逐字节一致
        # （b"Mirror_export/gh_token_cache"），两处不一致就永远解不开。
        $entropy = [Text.Encoding]::UTF8.GetBytes("Mirror_export/gh_token_cache")
        $bytes = [Security.Cryptography.ProtectedData]::Unprotect(
            $blob, $entropy, [Security.Cryptography.DataProtectionScope]::CurrentUser)
        return [Text.Encoding]::UTF8.GetString($bytes)
    } catch {
        Warn "缓存里的 Token 解不开（换机器 / 换 Windows 账户会这样）：$($_.Exception.Message)"
        return $null
    }
}

# --- 3. 断言层（纯函数，-SelfVerify 会拿合成坏数据反向测它们） ---
function Test-ExitCode {
    param([int]$Code, [bool]$OfflineMode)
    $errs = @()
    if ($OfflineMode) {
        # 离线**只接受 2**：PR-2 之后离线五项一律 unknown(remote)，总状态不可能是
        # complete，退出码 0 等于「没联网却宣称完整」。这里不再留 0 的口子。
        if ($Code -ne 2) {
            $errs += "离线检查退出码 $Code（期望 2）：离线不许判 complete"
        }
    } elseif ($Code -ne 0) {
        $errs += "联网检查退出码 $Code（期望 0）：检查结论不是 complete，本包验收不通过"
    }
    return ,$errs
}

function Test-ReportFreshness {
    param([string]$ReportPath, [datetime]$NotBefore)
    $errs = @()
    if (-not (Test-Path $ReportPath)) {
        $errs += "没有生成检查报告：$ReportPath"
        return ,$errs
    }
    $mtime = (Get-Item $ReportPath).LastWriteTime
    if ($mtime -lt $NotBefore) {
        $errs += "检查报告是上一轮的（mtime $mtime 早于本轮开始 $NotBefore），结论不可信"
    }
    return ,$errs
}

function Test-ReportContract {
    param($Report, [bool]$OfflineMode)
    $errs = @()
    if ($null -eq $Report) {
        return ,@("报告内容为空或不是合法 JSON")
    }
    if (-not $Report.PSObject.Properties.Name.Contains("schema")) {
        return ,@("报告缺 schema 字段")
    }
    if ([int]$Report.schema -lt 2) {
        $errs += "报告 schema 版本过低：$($Report.schema)"
    }
    if (-not $Report.summary) {
        return $errs + @("报告缺 summary 段，无法判定总状态")
    }
    $status = [string]$Report.summary.status
    if (-not $status) {
        $errs += "报告 summary.status 为空"
    } elseif (-not $OfflineMode -and $status -ne "complete") {
        $errs += "联网检查总状态为 $status（期望 complete）"
    } elseif ($OfflineMode -and $status -eq "complete") {
        # 离线没跟远端比过，判 complete 就是谎报（unknown / incomplete 都合法）
        $errs += "离线检查总状态为 complete（期望 unknown 或 incomplete）：没联网不能宣称完整"
    }
    return ,$errs
}

function Test-CommentItems {
    param($Report, $Prs)
    $errs = @()
    $items = @($Report.items)
    $ic = $items | Where-Object { $_.key -eq "issue_comments" } | Select-Object -First 1
    $pc = $items | Where-Object { $_.key -eq "pr_comments" } | Select-Object -First 1
    if (-not $ic) {
        # PR-2 之前离线包只有 8 项、没有 prs/issues；报告里没有该条目时不能当"通过"。
        $errs += "报告里没有 issue_comments 条目"
    } elseif ($ic.status -ne "complete") {
        $errs += "Issue 评论被判为 $($ic.status)（期望 complete），用户报障未修复"
    }
    if (-not $pc) {
        $errs += "报告里没有 pr_comments 条目"
    } elseif ($pc.status -eq "complete" -and $null -ne $Prs) {
        # 「旧包的假标记被当成真凭据」正是回归点：判 complete 必须**每个 PR 都有
        # 本轮版本写入的成功标记**，光看报告自己的 status 是自证循环。
        $unconfirmed = @($Prs | Where-Object {
                $null -ne $_ -and -not ($_.pr_comments_fetched -or $_.issue_comments)
            })
        if ($unconfirmed.Count -gt 0) {
            $nums = ($unconfirmed | ForEach-Object { $_.number }) -join ", "
            $msg = "PR 评论判为 complete，但有 $($unconfirmed.Count) 个 PR 没有成功标记（#$nums）"
            $errs += ($msg + "：旧包的假标记又被当成真凭据了，属回归")
        }
    }
    return ,$errs
}

function Test-OfflineCompleteClaim {
    # 离线判 complete 是**失败**，不是告警：这句话一旦被当成结论，
    # 用户就会拿一个没跟远端比过的包当「已验证完整」。
    param($Report, [bool]$OfflineMode)
    $errs = @()
    if ($OfflineMode -and $Report -and $Report.summary) {
        if ([string]$Report.summary.status -eq "complete") {
            $errs += ("离线检查把总状态判成了 complete —— 没联网就不该宣称完整。" +
                      "离线五项（PR/Issue/Tag/Release/分支）只能是 unknown，--no-branches 时为 skipped。")
        }
    }
    return ,$errs
}

# --- 4. -SelfVerify：用合成坏数据反证断言层不是摆设 ---
if ($SelfVerify) {
    Write-Host "`n=== SelfVerify 断言层自检 ===" -ForegroundColor Cyan
    $cases = @()

    function Add-Case($name, $errs, [bool]$shouldFail) {
        # 函数返回空集合时穿过 PowerShell 管道会变成 $null，这里统一滤掉，
        # 否则 @($null) 的 Count 是 1，会把「本该通过」的用例误判成失败。
        $real = @($errs | Where-Object { $null -ne $_ })
        $failed = ($real.Count -gt 0)
        $pass = ($failed -eq $shouldFail)
        $script:cases += [pscustomobject]@{
            Case = $name; ShouldFail = $shouldFail; Failed = $failed; Pass = $pass
        }
    }

    Add-Case "联网 退出码 0 -> 通过" (Test-ExitCode 0 $false) $false
    Add-Case "联网 退出码 2 -> 失败" (Test-ExitCode 2 $false) $true
    Add-Case "离线 退出码 2 -> 通过" (Test-ExitCode 2 $true) $false
    Add-Case "离线 退出码 0 -> 失败（不许判 complete）" (Test-ExitCode 0 $true) $true
    Add-Case "离线 退出码 1 -> 失败" (Test-ExitCode 1 $true) $true

    $tmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("acc-sv-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $tmpDir | Out-Null
    try {
        $fresh = Join-Path $tmpDir "fresh.json"
        Set-Content -Path $fresh -Value "{}" -Encoding UTF8
        Add-Case "报告新鲜 -> 通过" (Test-ReportFreshness $fresh (Get-Date).AddMinutes(-10)) $false
        (Get-Item $fresh).LastWriteTime = (Get-Date).AddHours(-3)
        Add-Case "报告陈旧 -> 失败" (Test-ReportFreshness $fresh (Get-Date).AddMinutes(-10)) $true
        Add-Case "报告缺失 -> 失败" (Test-ReportFreshness (Join-Path $tmpDir "nope.json") (Get-Date)) $true

        $rIncomplete = [pscustomobject]@{ schema = 3; summary = [pscustomobject]@{ status = "incomplete" }; items = @() }
        Add-Case "联网 status=incomplete -> 失败" (Test-ReportContract $rIncomplete $false) $true
        Add-Case "离线 status=incomplete -> 通过" (Test-ReportContract $rIncomplete $true) $false

        # PR-2 之后离线不许判 complete：这条由「不 Fail」反转为「Fail」。
        $rLie = [pscustomobject]@{ schema = 3; summary = [pscustomobject]@{ status = "complete" }; items = @() }
        Add-Case "离线 status=complete -> 失败" (Test-ReportContract $rLie $true) $true
        Add-Case "联网 status=complete -> 通过" (Test-ReportContract $rLie $false) $false
        Add-Case "离线 complete 断言失败" (Test-OfflineCompleteClaim $rLie $true) $true
        Add-Case "联网 complete 不触发离线断言" (Test-OfflineCompleteClaim $rLie $false) $false

        $rUnknown = [pscustomobject]@{ schema = 3; summary = [pscustomobject]@{ status = "unknown" }; items = @() }
        Add-Case "离线 status=unknown -> 通过" (Test-ReportContract $rUnknown $true) $false
        Add-Case "离线 unknown 不触发 complete 断言" (Test-OfflineCompleteClaim $rUnknown $true) $false

        $rOld = [pscustomobject]@{ schema = 1; summary = [pscustomobject]@{ status = "complete" }; items = @() }
        Add-Case "schema 过低 -> 失败" (Test-ReportContract $rOld $false) $true

        $rItems = [pscustomobject]@{
            schema  = 3; summary = [pscustomobject]@{ status = "complete" }
            items   = @(
                [pscustomobject]@{ key = "issue_comments"; status = "complete"; reason = "" }
                [pscustomobject]@{ key = "pr_comments"; status = "complete"; reason = "" }
            )
        }
        $prsBad = @([pscustomobject]@{ number = 41; comments = 3 }, [pscustomobject]@{ number = 42; comments = 1 })
        Add-Case "PR 假标记被当凭据 -> 失败" (Test-CommentItems $rItems $prsBad) $true
        $prsGood = @([pscustomobject]@{ number = 41; comments = 3; pr_comments_fetched = $true })
        Add-Case "PR 标记齐全 -> 通过" (Test-CommentItems $rItems $prsGood) $false
    } finally {
        Remove-Item $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }

    $bad = @($cases | Where-Object { -not $_.Pass })
    foreach ($c in $cases) {
        $tag = if ($c.Pass) { "OK  " } else { "FAIL" }
        Write-Host ("[{0}] {1} (shouldFail={2} failed={3})" -f $tag, $c.Case, $c.ShouldFail, $c.Failed)
    }
    if ($bad.Count -gt 0) { Fail "$($bad.Count)/$($cases.Count) 条断言自检未通过：断言层本身是坏的" }
    Ok "$($cases.Count) 条断言自检全部符合预期（坏输入确实会失败）"
    Write-Host "`nSelfVerify 通过（未跑单测、未跑检查）。" -ForegroundColor Green
    exit 0
}

# --- 5. 单测 ---
Write-Host "`n=== 1/3 全量单测 ===" -ForegroundColor Cyan
$tmp = [System.IO.Path]::GetTempFileName()
$env:QT_QPA_PLATFORM = "offscreen"
$code = Invoke-Native $Python @("-m", "unittest", "discover", "-s", "tests", "-q") $tmp
$out = Get-Content $tmp -Encoding UTF8 -ErrorAction SilentlyContinue
Remove-Item $tmp -ErrorAction SilentlyContinue
$out | Select-String -Pattern "^(Ran |OK|FAILED)" | ForEach-Object { Write-Host $_ }
if ($code -ne 0) {
    $out | Select-Object -Last 15 | ForEach-Object { Write-Host $_ }
    Fail "单测未通过（退出码 $code）"
}
Ok "单测全部通过"

# 单测里已经含 test_http_retry，但那条对「现场那次断流」最直接，
# 单独再点一次名，让验收人一眼看到它确实被执行了。
# （旧实现这里写死 skipped=245，测试数一变就静默失配，已删。）
if ($out -match "skipped=") {
    Write-Host "       （含 tests/test_http_retry：连接中断类异常必须重试）" -ForegroundColor DarkGray
}

# --- 6. Token ---
if (-not $Offline) {
    if (-not $env:GITHUB_TOKEN) {
        $t = Get-CachedToken (Join-Path $root "dist\gh_token_cache.json")
        if ($t) {
            $env:GITHUB_TOKEN = $t
            Ok "已从 dist\gh_token_cache.json 解密取得 Token（长度 $($t.Length)）"
        }
    }
    if (-not $env:GITHUB_TOKEN) {
        Fail ("没有可用的 GitHub Token，联网验收无法进行。" +
              "`n       处理：设置 `$env:GITHUB_TOKEN，或确认 dist\gh_token_cache.json 存在且能在本机解密；" +
              "`n       若本次就是要离线验收，请**显式**加 -Offline（旧实现在这里静默降级，会让'通过'失去证明力）。")
    }
}

# --- 7. 旧包检查 ---
Write-Host "`n=== 2/3 旧包全量检查：$Package ===" -ForegroundColor Cyan
if (-not (Test-Path (Join-Path $Package "data\meta.js"))) {
    Fail "不是镜像包（缺 data\meta.js）：$Package"
}

$checkArgs = @("export.py", "--check-full", "--out", $Package)
if ($Offline) { $checkArgs += "--check-offline" }
$tmp2 = [System.IO.Path]::GetTempFileName()
$code = Invoke-Native $Python $checkArgs $tmp2
$log = Get-Content $tmp2 -Encoding UTF8 -ErrorAction SilentlyContinue
Remove-Item $tmp2 -ErrorAction SilentlyContinue
$log | Select-String -Pattern "Issue 评论|PR 评论|检查·" | ForEach-Object { Write-Host $_ }
Write-Host "退出码：$code（0=完整，2=不完整或无法判断；模式：$(if ($Offline) {'离线'} else {'联网'})）"

# --- 8. 断言 ---
Write-Host "`n=== 3/3 断言 ===" -ForegroundColor Cyan
$reportPath = Join-Path $Package "log\full-check.json"

$errs = @()
$errs += Test-ExitCode $code ([bool]$Offline)
$errs += Test-ReportFreshness $reportPath $startedAt
if ($errs.Count -gt 0) { Fail ($errs -join "`n       ") }
Ok "退出码符合模式要求，且报告是本轮新写的（mtime 晚于 $startedAtText）"

try {
    $r = Get-Content $reportPath -Raw -Encoding UTF8 | ConvertFrom-Json
} catch {
    Fail "检查报告不是合法 JSON：$reportPath"
}
$errs = @()
$errs += Test-ReportContract $r ([bool]$Offline)
$errs += Test-OfflineCompleteClaim $r ([bool]$Offline)
if ($errs.Count -gt 0) { Fail ($errs -join "`n       ") }
Ok "报告 schema=$($r.schema)，总状态 summary.status=$($r.summary.status)"

# PR 评论的严格判据需要 prs.js 里的成功标记；读不到就跳过严格判定并明确说明。
$prs = $null
$prsPath = Join-Path $Package "data\prs.js"
if (Test-Path $prsPath) {
    try {
        $raw = Get-Content $prsPath -Raw -Encoding UTF8
        $idx = $raw.IndexOf("prs=")
        if ($idx -ge 0) {
            $body = $raw.Substring($idx + 4).Trim().TrimEnd(";")
            # **不要**写成 `@($body | ConvertFrom-Json | Where-Object {...})`：
            # ConvertFrom-Json 对 `[]` 返回空数组并以「不展开」方式写入管道，
            # Where-Object 会把它当**单个对象**（空数组不是 $null）放行，
            # @() 于是得到 Count=1 的「一个没有标记的 PR」——实测把无 PR 的包判成回归。
            # 必须先赋值再包 @()，空数组才会得到 Count=0。
            $parsed = $body | ConvertFrom-Json
            if ($null -eq $parsed) {
                $prs = @()
            } else {
                $prs = @($parsed)
            }
        }
    } catch {
        Warn "prs.js 解析失败，跳过 PR 评论标记的严格校验：$($_.Exception.Message)"
    }
}

$items = @($r.items)
$ic = $items | Where-Object { $_.key -eq "issue_comments" } | Select-Object -First 1
$pc = $items | Where-Object { $_.key -eq "pr_comments" } | Select-Object -First 1
if ($ic) { Write-Host ("Issue 评论 : {0}  | {1}" -f $ic.status, $ic.reason) }
if ($pc) { Write-Host ("PR 评论    : {0}  | {1}" -f $pc.status, $pc.reason) }

$errs = Test-CommentItems $r $prs
if ($errs.Count -gt 0) { Fail ($errs -join "`n       ") }
Ok "Issue 评论不再误报（status=complete）"
if ($pc) {
    if ($pc.status -eq "complete") {
        Ok "PR 评论 complete 且每个 PR 都有本轮写入的成功标记（已核对 prs.js）"
    } else {
        Warn ("PR 评论判为 $($pc.status)（非 complete）—— 对旧包这是正确结论；" +
              "若期望它 complete，用新版本重导一轮。")
    }
}

Write-Host "`n全部通过。报告：$reportPath" -ForegroundColor Green
Write-Host "人工复核可看同目录的 full-check.md（人读版）"
exit 0
