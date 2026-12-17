# RangeLab 停止公网部署脚本
# 双击“停止公网部署.bat”即可：停止后台运行的公网隧道与平台服务，并清理状态文件。
# 说明：会停止本次公网部署启动的平台服务（app.py）；若此前单独用“启动平台.bat”开过本机平台，
#       也会一并停止，需要时重新双击“启动平台.bat”即可。

$ErrorActionPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot
if ((Split-Path -Leaf $PSScriptRoot) -ne '_launcher') { $root = $PSScriptRoot }

$envRoot = $null
foreach ($cand in @((Join-Path $root '运行环境'), (Join-Path $root '..\运行环境'))) {
    if (Test-Path $cand) { $envRoot = (Resolve-Path $cand).Path; break }
}
if (-not $envRoot) { $envRoot = Join-Path $root '运行环境' }
$stateFile = Join-Path $envRoot 'public\deploy_state.json'

$killed = @()

function Stop-Tree([int]$processId, [string]$label) {
    if (-not $processId) { return }
    $proc = Get-Process -Id $processId -ErrorAction SilentlyContinue
    if (-not $proc) { return }
    try { & taskkill.exe /PID $processId /T /F *> $null } catch { }
    try { if (Get-Process -Id $processId -ErrorAction SilentlyContinue) { Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue } } catch { }
    $script:killed += "$label#$processId"
}

if (Test-Path $stateFile) {
    try {
        $state = Get-Content $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json
        Stop-Tree ([int]$state.tunnel_pid) 'tunnel'
        Stop-Tree ([int]$state.app_pid) 'python'
    } catch { }
}

# 兜底：按命令行特征找残留的隧道进程（仅匹配免账号隧道）。
$sshTunnels = Get-CimInstance Win32_Process -Filter "Name='ssh.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'srv\.us|serveo\.net|localhost\.run|pinggy\.io' }
foreach ($t in $sshTunnels) {
    Stop-Tree ([int]$t.ProcessId) 'ssh'
}

$cfTunnels = Get-CimInstance Win32_Process -Filter "Name='cloudflared.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'tunnel' -and $_.CommandLine -match '127\.0\.0\.1:\d+' }
foreach ($t in $cfTunnels) {
    Stop-Tree ([int]$t.ProcessId) 'cloudflared'
}

$tmProcs = Get-CimInstance Win32_Process -Filter "Name='node.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'tunnelmole' }
foreach ($t in $tmProcs) {
    Stop-Tree ([int]$t.ProcessId) 'tunnelmole'
}

# 平台服务（app.py，仅匹配落在本项目目录/本运行环境内的进程）。
$apps = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'app\.py' -and $_.CommandLine -notmatch 'unittest|accept_live' }
foreach ($a in $apps) {
    if ($a.CommandLine -match '平台源码' -or $a.CommandLine -match 'web-range-platform' -or $a.CommandLine -match '运行环境\\\.(range|verify)-venv') {
        Stop-Tree ([int]$a.ProcessId) 'python'
    }
}

try { Remove-Item $stateFile -Force -ErrorAction SilentlyContinue } catch { }

Write-Host ""
if ($killed.Count -gt 0) {
    $uniq = $killed | Select-Object -Unique
    Write-Host "[RangeLab] 已停止：$($uniq -join '、')" -ForegroundColor Green
} else {
    Write-Host '[RangeLab] 没有发现正在运行的公网部署进程。' -ForegroundColor DarkGray
}
Write-Host '[RangeLab] 公网访问已关闭。'
Write-Host ""
