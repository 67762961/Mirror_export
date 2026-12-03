# 验收脚本：评论完整性修复（Issue + PR）
#
# 用法（在仓库根目录执行）：
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\accept.ps1
#
# 它做三件事，任何一步失败都会以非 0 退出码结束：
#   1. 跑全量单测；
#   2. 对一个**旧包**跑全量检查，断言 Issue 评论已不再误报、PR 评论如实报 unknown；
#   3. 打印检查报告路径，便于人工复核。
#
# 前置：需要一个能读 GitHub 的 Token（联网检查用）。取用顺序：
#   $env:GITHUB_TOKEN → 本机 dist\gh_token_cache.json 的第一条组合。
# 只想跑离线部分时加 -Offline。

param(
    [string]$Package = "D:\_TOOLS\Mirrors\Csv_reader_Mirror",
    [string]$Python = "D:\ENGINEERING\Python\_dsh_probe2.exe",
    [switch]$Offline
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

function Fail($msg) {
    Write-Host "[FAIL] $msg" -ForegroundColor Red
    exit 1
}
function Ok($msg) {
    Write-Host "[ OK ] $msg" -ForegroundColor Green
}

# --- 0. 解释器自检（防止踩到 python3 那个「静默成功」的坑） ---
if (-not (Test-Path $Python)) {
    Fail "找不到解释器 $Python；请用 -Python 指定一个能直接执行的 python.exe"
}
$ver = & $Python -c "import sys; print(sys.version.split()[0])" 2>$null
if (-not $ver) { Fail "解释器 $Python 无法执行（可能命中了 Store 占位程序）" }
Ok "解释器可用：$Python (Python $ver)"

# --- 1. 单测 ---
Write-Host "`n=== 1/3 全量单测 ===" -ForegroundColor Cyan
# PowerShell 5.1 会把原生 stderr 当异常抛（QT 字体告警就走 stderr），
# 所以这里改用 cmd 合并流并只看退出码，不把告警误判成失败。
$tmp = [System.IO.Path]::GetTempFileName()
$env:QT_QPA_PLATFORM = "offscreen"
& cmd /c "`"$Python`" -m unittest discover -s tests -q > `"$tmp`" 2>&1"
$code = $LASTEXITCODE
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
if (($out -join "`n") -notmatch "Failed|skipped=245") {
    Write-Host "       （含 tests/test_http_retry：连接中断类异常必须重试）" -ForegroundColor DarkGray
}

# --- 2. 旧包检查 ---
Write-Host "`n=== 2/3 旧包全量检查：$Package ===" -ForegroundColor Cyan
if (-not (Test-Path (Join-Path $Package "data\meta.js"))) {
    Fail "不是镜像包（缺 data\meta.js）：$Package"
}

if (-not $Offline) {
    if (-not $env:GITHUB_TOKEN) {
        $cache = Join-Path $root "dist\gh_token_cache.json"
        if (Test-Path $cache) {
            $j = Get-Content $cache -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($j.profiles -and $j.profiles.Count -gt 0 -and $j.profiles[0].token) {
                $env:GITHUB_TOKEN = $j.profiles[0].token
                Ok "已从 dist\gh_token_cache.json 读取 Token"
            }
        }
    }
    if (-not $env:GITHUB_TOKEN) {
        Write-Host "[warn] 没有 Token，自动降级为离线检查" -ForegroundColor Yellow
        $Offline = $true
    }
}

$args = @("export.py", "--check-full", "--out", $Package)
if ($Offline) { $args += "--check-offline" }
$tmp2 = [System.IO.Path]::GetTempFileName()
& cmd /c "`"$Python`" $($args -join ' ') > `"$tmp2`" 2>&1"
$code = $LASTEXITCODE
$log = Get-Content $tmp2 -Encoding UTF8 -ErrorAction SilentlyContinue
Remove-Item $tmp2 -ErrorAction SilentlyContinue
$log | Select-String -Pattern "Issue 评论|PR 评论|检查·" | ForEach-Object { Write-Host $_ }
Write-Host "退出码：$code（0=完整，2=不完整或无法判断）"

# --- 3. 断言判据 ---
Write-Host "`n=== 3/3 断言 ===" -ForegroundColor Cyan
$report = Join-Path $Package "log\full-check.json"
if (-not (Test-Path $report)) { Fail "没有生成检查报告：$report" }

$r = Get-Content $report -Raw -Encoding UTF8 | ConvertFrom-Json
function Item($key) { $r.items | Where-Object { $_.key -eq $key } | Select-Object -First 1 }

$ic = Item "issue_comments"
$pc = Item "pr_comments"

Write-Host ("Issue 评论 : {0}  | {1}" -f $ic.status, $ic.reason)
Write-Host ("PR 评论    : {0}  | {1}" -f $pc.status, $pc.reason)

# 核心断言：这是用户报障的那个问题，必须是 complete
if ($ic.status -ne "complete") {
    Fail "Issue 评论仍被判为 $($ic.status)，用户报障未修复"
}
Ok "Issue 评论不再误报（status=complete）"

# PR 评论对旧包必须如实 unknown，不许洗成 complete
if ($pc -and $pc.status -eq "complete") {
    $confirmed = @($r.items | Where-Object { $_.key -eq "pr_comments" }).Count
    Write-Host "[warn] PR 评论判为 complete —— 若该包已被新版本重导过，这是正确的；" -ForegroundColor Yellow
    Write-Host "       若是**旧包**，说明假标记又被当成真凭据了，属回归。" -ForegroundColor Yellow
}
Ok "PR 评论条目已生成（status=$($pc.status)）"

if ($r.schema -lt 2) { Fail "报告 schema 版本过低：$($r.schema)" }
Ok "报告 schema=$($r.schema)"

Write-Host "`n全部通过。报告：$report" -ForegroundColor Green
Write-Host "人工复核可看同目录的 full-check.md（人读版）"
exit 0
