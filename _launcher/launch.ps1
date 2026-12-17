param([switch]$NoBrowser)

# RangeLab 一键启动脚本
# 双击“启动平台.bat”即可；本脚本负责：定位项目 -> 准备运行环境 -> 选空闲端口 -> 启动服务 -> 打开浏览器。
# 兼容两种目录布局：
#   1) 交付包 / 工作区根：根目录下有 启动平台.bat、_launcher、平台源码、运行环境（含 wheels 离线依赖）
#   2) 源码仓库：根目录本身就是项目（app.py + range_data.py），运行环境与 wheels 可放在同级或 运行环境/ 下

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot

function Write-Step([string]$text) { Write-Host "[RangeLab] $text" -ForegroundColor DarkGray }
function Write-Ok([string]$text) { Write-Host "[RangeLab] $text" -ForegroundColor Green }
function Write-Warn2([string]$text) { Write-Host "[RangeLab] $text" -ForegroundColor Yellow }
function Write-Err([string]$text) { Write-Host "[RangeLab] $text" -ForegroundColor Red }

try { $Host.UI.RawUI.WindowTitle = 'RangeLab 平台控制台（关闭窗口即停止服务）' } catch {}

function Pause-Exit([int]$code) {
    Write-Host ""
    Read-Host "按回车键关闭窗口"
    exit $code
}

# ---------- 1. 定位项目 ----------
$projectCandidates = @(
    $root,
    (Join-Path $root '平台源码'),
    (Join-Path $root 'ADP Monday v2\ADP Monday v2\web-range-platform-dev\web-range-platform'),
    (Join-Path $root 'ADP Monday v2\ADP Monday v2\web-range-platform'),
    (Join-Path $root 'ADP Monday v2\ADP Monday v2\web-range-platform-dev')
)
$project = $null
foreach ($candidate in $projectCandidates) {
    if ((Test-Path (Join-Path $candidate 'app.py')) -and (Test-Path (Join-Path $candidate 'range_data.py'))) {
        $project = $candidate; break
    }
}
if (-not $project) {
    Write-Warn2 '固定路径下没有找到项目，正在目录里搜索 app.py ...'
    $found = Get-ChildItem -Path $root -Recurse -Filter 'app.py' -File -Depth 6 -ErrorAction SilentlyContinue |
        Where-Object { Test-Path (Join-Path $_.DirectoryName 'range_data.py') } |
        Select-Object -First 1
    if ($found) { $project = $found.DirectoryName }
}
if (-not $project) {
    Write-Err '找不到项目目录（需要包含 app.py 与 range_data.py 的目录）。'
    Pause-Exit 1
}
Write-Step "项目目录：$project"

# ---------- 2. 准备 Python 运行环境 ----------
function Get-PythonProbe($exe, $argList) {
    if (-not (Test-Path $exe)) { return $null }
    try {
        $raw = & $exe @argList -c "import sys;print(sys.version_info[0],sys.version_info[1])" 2>$null
    } catch { return $null }
    if (-not $raw) { return $null }
    $parts = ([string]$raw).Trim().Split(' ')
    if ($parts.Count -lt 2) { return $null }
    $major = [int]$parts[0]
    $minor = [int]$parts[1]
    if ($major -lt 3 -or ($major -eq 3 -and $minor -lt 10)) { return $null }
    $flask = $null
    try {
        $flask = & $exe @argList -c "import importlib.metadata as m;print(m.version('flask'))" 2>$null
    } catch { $flask = $null }
    if ($flask) { $flask = ([string]$flask).Trim() }
    return [pscustomobject]@{ Exe = $exe; Args = $argList; Version = "$major.$minor"; Flask = $flask }
}

$parentDir = Split-Path -Parent $root
$venvCandidates = @(
    (Join-Path $root '运行环境\.range-venv\Scripts\python.exe'),
    (Join-Path $parentDir '运行环境\.range-venv\Scripts\python.exe'),
    (Join-Path $root '运行环境\.verify-venv\Scripts\python.exe'),
    (Join-Path $parentDir '运行环境\.verify-venv\Scripts\python.exe'),
    (Join-Path $root '.range-venv\Scripts\python.exe'),
    (Join-Path $root '.verify-venv\Scripts\python.exe'),
    (Join-Path $project '.venv\Scripts\python.exe'),
    (Join-Path $env:USERPROFILE '.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe')
)
$bareCandidates = @()
foreach ($name in @('py', 'python', 'python3')) {
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if ($cmd) {
        $extra = @()
        if ($name -eq 'py') { $extra = @('-3') }
        $bareCandidates += [pscustomobject]@{ Exe = $cmd.Source; Args = $extra }
    }
}

$ready = $null       # 已装好 Flask 的解释器
$fallback = $null    # 能跑但没装 Flask 的解释器
$checked = @()
foreach ($path in $venvCandidates) {
    if (-not (Test-Path $path)) { continue }
    $probe = Get-PythonProbe $path @()
    if (-not $probe) { continue }
    $checked += $path
    if ($probe.Flask) { $ready = $probe; break }
    if (-not $fallback) { $fallback = $probe }
}
if (-not $ready) {
    foreach ($cand in $bareCandidates) {
        $probe = Get-PythonProbe $cand.Exe $cand.Args
        if (-not $probe) { continue }
        $checked += "$($cand.Exe) $($cand.Args -join ' ')"
        if ($probe.Flask) { $ready = $probe; break }
        if (-not $fallback) { $fallback = $probe }
    }
}

$requirements = Join-Path $project 'requirements.txt'
$envRoot = Join-Path $root '运行环境'
if (-not (Test-Path $envRoot)) { New-Item -ItemType Directory -Path $envRoot -Force | Out-Null }
$rangeVenv = Join-Path $envRoot '.range-venv'
$rangeVenvPython = Join-Path $rangeVenv 'Scripts\python.exe'

# 离线 wheels 查找：交付包、工作区、仓库同级/内部
$wheelCandidates = @(
    (Join-Path $envRoot 'wheels'),
    (Join-Path $root 'wheels'),
    (Join-Path $parentDir '运行环境\wheels'),
    (Join-Path $project 'wheels')
)
$wheels = $null
foreach ($candidate in $wheelCandidates) {
    if (Test-Path (Join-Path $candidate 'flask-3.1.3-py3-none-any.whl')) { $wheels = $candidate; break }
}

$systemReady = $ready
# 交付包自带离线 wheels 时，优先在 运行环境\.range-venv 建固定版本环境（离线、可复现）；
# 源码仓库没有 wheels 时沿用现成可用解释器，保持原有快速启动体验。
if ($wheels -and (-not (Test-Path $rangeVenvPython)) -and $ready) {
    $fallback = $ready
    $ready = $null
}
if (-not $ready) {
    if (-not $fallback) {
        Write-Err '没有找到可用的 Python 3.10+ 运行环境。'
        Write-Err '请安装 Python 3.10 或更新版本（安装时勾选 Add python.exe to PATH），然后重新双击启动。'
        Pause-Exit 1
    }
    if (Test-Path $rangeVenvPython) {
        $oldProbe = Get-PythonProbe $rangeVenvPython @()
        if (-not $oldProbe) {
            Write-Warn2 '旧的 .range-venv 已失效，正在重建 ...'
            Remove-Item $rangeVenv -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    if (-not (Test-Path $rangeVenvPython)) {
        Write-Step "没有现成的运行环境，用 Python $($fallback.Version) 创建 .range-venv ..."
        try { & $fallback.Exe @($fallback.Args) -m venv $rangeVenv | Out-Host } catch { }
    }
    if (Test-Path $rangeVenvPython) {
        $installed = $false
        if ($wheels) {
            Write-Step "正在从离线依赖包安装 Flask（$wheels）..."
            try {
                & $rangeVenvPython -m pip install --disable-pip-version-check -q --no-index --find-links $wheels -r $requirements | Out-Host
                $probe = Get-PythonProbe $rangeVenvPython @()
                if ($probe -and $probe.Flask) { $ready = $probe; $installed = $true }
            } catch { $installed = $false }
        }
        if (-not $installed) {
            Write-Step '正在联网安装依赖 Flask ...'
            try { & $rangeVenvPython -m pip install --disable-pip-version-check -q -r $requirements | Out-Host } catch { }
            $probe = Get-PythonProbe $rangeVenvPython @()
            if ($probe -and $probe.Flask) { $ready = $probe }
        }
    }
    if (-not $ready -and $systemReady) {
        Write-Warn2 '本地运行环境准备失败，改用系统 Python 继续启动。'
        $ready = $systemReady
    }
}

if (-not $ready) {
    Write-Err '没有找到可用的 Python 3.10+ 运行环境，或 Flask 安装失败。'
    Write-Err '请检查网络后重试，或安装 Python 3.10 或更新版本（安装时勾选 Add python.exe to PATH）。'
    Pause-Exit 1
}
Write-Ok "运行环境：Python $($ready.Version)，Flask $($ready.Flask)"
$pythonExe = $ready.Exe
$pythonArgs = @($ready.Args)

# ---------- 3. 选一个空闲端口 ----------
function Test-PortOpen([int]$port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync('127.0.0.1', $port)
        if ($task.Wait(300) -and $client.Connected) { return $true }
        return $false
    } catch { return $false }
    finally { try { $client.Close() } catch {} }
}

$port = 5000
while ($port -le 5010 -and (Test-PortOpen $port)) { $port++ }
if ($port -gt 5010) {
    Write-Err '端口 5000-5010 都被占用了，请关闭占用端口的程序后重试。'
    Pause-Exit 1
}
if ($port -ne 5000) { Write-Warn2 "5000 端口被占用，改用 $port 端口。" }

# ---------- 4. 启动服务 ----------
$env:PORT = "$port"
$url = "http://127.0.0.1:$port/"
Write-Step '正在启动 Flask 服务 ...'
$server = Start-Process -FilePath $pythonExe -ArgumentList (@($pythonArgs) + @('app.py')) -WorkingDirectory $project -PassThru -NoNewWindow

$online = $false
for ($i = 0; $i -lt 100; $i++) {
    $server.Refresh()
    if ($server.HasExited) { break }
    if (Test-PortOpen $port) { $online = $true; break }
    Start-Sleep -Milliseconds 300
}

if (-not $online) {
    Write-Err '服务没有成功启动，请查看上面输出的错误信息。'
    try { if (-not $server.HasExited) { $server.Kill() } } catch {}
    Pause-Exit 1
}

if (-not $NoBrowser) { Start-Process $url | Out-Null }

Write-Host ""
Write-Ok '=================================================='
Write-Ok '  RangeLab 平台已启动'
Write-Ok '=================================================='
Write-Host "  平台首页：$url"
Write-Host "  管理员台：${url}admin/login      账号 admin / admin123"
Write-Host "  队伍入口：${url}team/login       账号 team1/team123、team2/team123"
Write-Host ""
Write-Warn2 '注意：每次启动都会把上一次的比赛实例结算并归档（队伍端不再显示，管理员可在“发布管理”里查看和删除）。'
Write-Host '关闭本窗口或按 Ctrl+C 即可停止平台。'
Write-Host ""

try { Wait-Process -Id $server.Id } catch {}
Write-Host ''
Write-Step '平台已停止。'
