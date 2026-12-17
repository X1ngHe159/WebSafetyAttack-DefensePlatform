param(
    [switch]$NoBrowser,
    [string]$Port = "",
    [ValidateSet('auto', 'srv.us', 'cloudflared', 'tunnelmole', 'serveo')]
    [string]$Provider = 'auto'
)

# RangeLab 公网部署脚本（v2）
# 双击“公网部署.bat”即可：定位项目 -> 选用运行环境 -> 启动平台服务（仅监听 127.0.0.1）
#   -> 依次尝试免账号隧道（srv.us -> Cloudflare 快速隧道 -> tunnelmole -> serveo）
#   -> 输出公网 HTTPS 地址。服务与隧道启动后常驻后台，本窗口可关闭。
# 停止：运行“停止公网部署.bat”（或重新运行本脚本，会自动替换上一次部署）。
# 说明：
#   - 公网地址由第三方隧道服务临时分配，本机关机/断网/重启隧道后会变化；本机需保持开机联网。
#   - 平台为课堂靶场（含故意设计的漏洞与弱口令账号），演示结束后请及时停止公网访问。
# 兼容两种目录布局：工作区根（含 平台源码/ 与 运行环境/）与源码仓库根（app.py 直接在本目录）。

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if ((Split-Path -Leaf $PSScriptRoot) -ne '_launcher') { $root = $PSScriptRoot }

function Write-Step([string]$text) { Write-Host "[RangeLab] $text" -ForegroundColor DarkGray }
function Write-Ok([string]$text) { Write-Host "[RangeLab] $text" -ForegroundColor Green }
function Write-Warn2([string]$text) { Write-Host "[RangeLab] $text" -ForegroundColor Yellow }
function Write-Err([string]$text) { Write-Host "[RangeLab] $text" -ForegroundColor Red }

function Fail([string]$msg) {
    Write-Host ""
    Write-Err "公网部署失败：$msg"
    exit 1
}

function Test-PortFree([int]$p) {
    $listener = $null
    try {
        $listener = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback, $p)
        $listener.Start()
        $listener.Stop()
        return $true
    } catch {
        return $false
    }
}

function Get-HttpCode([string]$url, [int]$timeoutSec = 5) {
    try {
        $out = & curl.exe -s -o NUL -m $timeoutSec -w "%{http_code}" $url 2>$null
        return ([string]$out).Trim()
    } catch {
        return "000"
    }
}

function Get-LogText([string[]]$paths) {
    $text = ''
    foreach ($f in $paths) {
        if ($f -and (Test-Path $f)) {
            try { $text += [string](Get-Content $f -Raw -Encoding UTF8 -ErrorAction SilentlyContinue) } catch { }
        }
    }
    return $text
}

function Get-LogTail([string[]]$paths, [int]$count = 8) {
    $text = (Get-LogText $paths) -replace "`r", ''
    $lines = $text -split "`n" | Where-Object { $_.Trim() -ne '' } | Select-Object -Last $count
    return ($lines -join ' | ')
}

function Stop-ProcessTree([int]$processId) {
    try { & taskkill.exe /PID $processId /T /F *> $null } catch { }
    try {
        $p = Get-Process -Id $processId -ErrorAction SilentlyContinue
        if ($p) { Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue }
    } catch { }
}

# ---------- 0. 清理上一次部署 ----------
$stopScript = Join-Path $PSScriptRoot 'stop_public.ps1'
if (Test-Path $stopScript) {
    Write-Step '正在清理上一次的公网部署（如有）...'
    try { & $stopScript *> $null } catch { }
}

# ---------- 1. 定位项目 ----------
$projectCandidates = @(
    (Join-Path $root '平台源码'),
    $root,
    (Join-Path $root 'web-range-platform-dev\web-range-platform'),
    (Join-Path $root 'ADP Monday v2\ADP Monday v2\web-range-platform-dev\web-range-platform')
)
$project = $null
foreach ($cand in $projectCandidates) {
    if ((Test-Path (Join-Path $cand 'app.py')) -and (Test-Path (Join-Path $cand 'range_data.py'))) {
        $project = (Resolve-Path $cand).Path
        break
    }
}
if (-not $project) {
    $found = Get-ChildItem -Path $root -Recurse -Filter 'app.py' -ErrorAction SilentlyContinue |
        Where-Object { Test-Path (Join-Path $_.DirectoryName 'range_data.py') } |
        Select-Object -First 1
    if ($found) { $project = $found.DirectoryName }
}
if (-not $project) { Fail '找不到平台源码目录（应包含 app.py 与 range_data.py）。' }
Write-Step "项目目录：$project"

# 运行环境根目录（venv / cloudflared / public 状态所在处）
$envRoot = $null
foreach ($cand in @((Join-Path $root '运行环境'), (Join-Path $root '..\运行环境'))) {
    if (Test-Path $cand) { $envRoot = (Resolve-Path $cand).Path; break }
}
if (-not $envRoot) { $envRoot = Join-Path $root '运行环境' }
New-Item -ItemType Directory -Force -Path $envRoot | Out-Null

# ---------- 2. 选用运行环境（优先已有 venv；没有则提示先跑一次启动脚本） ----------
$venvCandidates = @(
    (Join-Path $envRoot '.range-venv'),
    (Join-Path $envRoot '.verify-venv'),
    (Join-Path $root '.range-venv'),
    (Join-Path $root '.verify-venv'),
    (Join-Path $project '.venv'),
    (Join-Path $project '..\运行环境\.range-venv')
)
$venv = $null
foreach ($cand in $venvCandidates) {
    if ((Test-Path (Join-Path $cand 'Scripts\python.exe')) -and
        (Test-Path (Join-Path $cand 'Lib\site-packages\flask'))) {
        $venv = (Resolve-Path $cand).Path
        break
    }
}
if (-not $venv) {
    Fail '没有可用的运行环境。请先双击「启动平台.bat」完成一次环境准备（会自动创建 运行环境\.range-venv），再运行公网部署。'
}
$python = Join-Path $venv 'Scripts\python.exe'
Write-Step "运行环境：$venv"

# ---------- 3. 选空闲端口 ----------
$candidates = @()
if ($Port -ne '') { $candidates = @([int]$Port) } else { $candidates = 5000..5010 }
$chosen = 0
foreach ($p in $candidates) {
    if (Test-PortFree $p) { $chosen = $p; break }
}
if ($chosen -eq 0) { Fail '5000-5010 端口都被占用，请先关闭占用端口的程序后重试。' }

# ---------- 4. 日志与状态文件 ----------
$stateDir = Join-Path $envRoot 'public'
New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
$appOut = Join-Path $stateDir 'app.out.log'
$appErr = Join-Path $stateDir 'app.err.log'
$stateFile = Join-Path $stateDir 'deploy_state.json'
foreach ($f in @($appOut, $appErr, $stateFile)) {
    try { Remove-Item $f -Force -ErrorAction SilentlyContinue } catch { }
}

$pyProc = $null
$tunnelProc = $null
$tunnelKind = ''
$publicUrl = $null
$failNotes = @()

# 隧道尝试函数：成功时设置 $script:tunnelProc / $script:tunnelKind / $script:publicUrl，失败返回 $null
function Try-SrvUs([int]$port) {
    $ssh = Join-Path $env:SystemRoot 'System32\OpenSSH\ssh.exe'
    if (-not (Test-Path $ssh)) { $script:failNotes += 'srv.us：本机没有 OpenSSH 客户端（ssh.exe）'; return $null }
    $key = Join-Path $stateDir 'srvus_key'
    if (-not (Test-Path $key)) {
        $kg = Join-Path $env:SystemRoot 'System32\OpenSSH\ssh-keygen.exe'
        if (Test-Path $kg) { try { & $kg -t ed25519 -f $key -N '""' -C 'ranglab' *> $null } catch { } }
    }
    if (-not (Test-Path $key)) { $script:failNotes += 'srv.us：生成隧道密钥失败'; return $null }
    $log = Join-Path $stateDir 'srvus.log'
    $err = $log + '.err'
    foreach ($f in @($log, $err)) { try { Remove-Item $f -Force -ErrorAction SilentlyContinue } catch { } }
    $sshArgs = @('-T', '-i', $key, '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=no',
        '-o', 'UserKnownHostsFile=NUL', '-o', 'ServerAliveInterval=30',
        '-o', 'ExitOnForwardFailure=yes', '-o', 'ConnectTimeout=15',
        '-R', "1:127.0.0.1:$port", 'srv.us')
    $proc = Start-Process -FilePath $ssh -ArgumentList $sshArgs -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $log -RedirectStandardError $err
    $url = $null
    for ($i = 0; $i -lt 38; $i++) {
        Start-Sleep -Milliseconds 800
        $text = Get-LogText @($log, $err)
        if ($text -match 'https://[a-z0-9]+\.srv\.us') { $url = $Matches[0]; break }
        if ($proc.HasExited) { break }
    }
    if (-not $url) {
        Stop-ProcessTree $proc.Id
        $script:failNotes += "srv.us：隧道未建立（$(Get-LogTail @($log, $err, $log, $err))）"
        return $null
    }
    $script:tunnelProc = $proc
    $script:tunnelKind = 'srv.us'
    return $url
}

function Try-Cloudflared([int]$port) {
    $cfCandidates = @(
        (Join-Path $envRoot 'cloudflared\cloudflared.exe'),
        (Join-Path $root 'cloudflared.exe'),
        (Join-Path $root '运行环境\cloudflared\cloudflared.exe')
    )
    $cf = $null
    foreach ($cand in $cfCandidates) {
        if (Test-Path $cand) { $cf = (Resolve-Path $cand).Path; break }
    }
    if (-not $cf) {
        $targetDir = Join-Path $envRoot 'cloudflared'
        New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
        $target = Join-Path $targetDir 'cloudflared.exe'
        $sources = @(
            'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe',
            'https://gh-proxy.com/https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe'
        )
        foreach ($src in $sources) {
            try {
                Write-Step "正在下载 cloudflared（约 55 MB，来源：$($src.Split('/')[2])）..."
                & curl.exe -sS -L -m 300 -o $target $src 2>$null
                if ((Test-Path $target) -and ((Get-Item $target).Length -gt 20000000)) { $cf = $target; break }
            } catch { }
            if (Test-Path $target) { Remove-Item $target -Force -ErrorAction SilentlyContinue }
        }
    }
    if (-not $cf) { $script:failNotes += 'cloudflared：未找到程序且下载失败'; return $null }
    $log = Join-Path $stateDir 'cloudflared.out.log'
    $err = Join-Path $stateDir 'cloudflared.err.log'
    foreach ($f in @($log, $err)) { try { Remove-Item $f -Force -ErrorAction SilentlyContinue } catch { } }
    $cfArgs = @('tunnel', '--url', "http://127.0.0.1:$port", '--no-autoupdate')
    $proc = Start-Process -FilePath $cf -ArgumentList $cfArgs -WorkingDirectory $envRoot -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $log -RedirectStandardError $err
    $url = $null
    for ($i = 0; $i -lt 45; $i++) {
        Start-Sleep -Milliseconds 1000
        $text = Get-LogText @($err, $log)
        if ($text -match 'https://[a-z0-9-]+\.trycloudflare\.com') { $url = $Matches[0]; break }
        if ($proc.HasExited) { break }
    }
    if (-not $url) {
        Stop-ProcessTree $proc.Id
        $script:failNotes += "cloudflared：隧道未建立（$(Get-LogTail @($err, $log))）"
        return $null
    }
    $script:tunnelProc = $proc
    $script:tunnelKind = 'cloudflared'
    return $url
}

function Try-Tunnelmole([int]$port) {
    $npx = Get-Command npx.cmd -ErrorAction SilentlyContinue
    if (-not $npx) { $npx = Get-Command npx -ErrorAction SilentlyContinue }
    if (-not $npx) { $script:failNotes += 'tunnelmole：未找到 npx（需安装 Node.js）'; return $null }
    $log = Join-Path $stateDir 'tunnelmole.log'
    $err = $log + '.err'
    foreach ($f in @($log, $err)) { try { Remove-Item $f -Force -ErrorAction SilentlyContinue } catch { } }
    $proc = Start-Process -FilePath 'cmd.exe' -ArgumentList @('/c', "npx -y tunnelmole $port") -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $log -RedirectStandardError $err
    $url = $null
    for ($i = 0; $i -lt 55; $i++) {
        Start-Sleep -Milliseconds 1000
        $text = Get-LogText @($log, $err)
        if ($text -match 'https://[a-z0-9-]+\.tunnelmole\.net') { $url = $Matches[0]; break }
        if ($proc.HasExited) { break }
    }
    if (-not $url) {
        Stop-ProcessTree $proc.Id
        $script:failNotes += "tunnelmole：隧道未建立（$(Get-LogTail @($log, $err))）"
        return $null
    }
    $script:tunnelProc = $proc
    $script:tunnelKind = 'tunnelmole'
    return $url
}

function Try-Serveo([int]$port) {
    $ssh = Join-Path $env:SystemRoot 'System32\OpenSSH\ssh.exe'
    if (-not (Test-Path $ssh)) { $script:failNotes += 'serveo：本机没有 OpenSSH 客户端（ssh.exe）'; return $null }
    $log = Join-Path $stateDir 'serveo.log'
    $err = $log + '.err'
    foreach ($f in @($log, $err)) { try { Remove-Item $f -Force -ErrorAction SilentlyContinue } catch { } }
    $sshArgs = @('-T', '-o', 'StrictHostKeyChecking=no', '-o', 'UserKnownHostsFile=NUL',
        '-o', 'ServerAliveInterval=30', '-o', 'ExitOnForwardFailure=yes', '-o', 'ConnectTimeout=15',
        '-R', "80:127.0.0.1:$port", 'serveo.net')
    $proc = Start-Process -FilePath $ssh -ArgumentList $sshArgs -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $log -RedirectStandardError $err
    $url = $null
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 800
        $text = Get-LogText @($log, $err)
        if ($text -match 'https://[a-z0-9.-]+\.serveousercontent\.com') { $url = $Matches[0]; break }
        if ($proc.HasExited) { break }
    }
    if (-not $url) {
        Stop-ProcessTree $proc.Id
        $script:failNotes += "serveo：隧道未建立（$(Get-LogTail @($log, $err))）"
        return $null
    }
    $script:tunnelProc = $proc
    $script:tunnelKind = 'serveo'
    return $url
}

try {
    # ---------- 5. 启动平台服务（只监听 127.0.0.1） ----------
    $env:WEB_RANGE_TRUSTED_HOSTS = '.trycloudflare.com,.srv.us,.tunnelmole.net,.serveousercontent.com,.lhr.life'
    $env:WEB_RANGE_COOKIE_SECURE = '1'
    $env:PORT = "$chosen"
    Write-Step "正在启动平台服务（本机端口 $chosen）..."
    $pyProc = Start-Process -FilePath $python -ArgumentList 'app.py' -WorkingDirectory $project `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput $appOut -RedirectStandardError $appErr
    $ready = $false
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 750
        if ((Get-HttpCode "http://127.0.0.1:$chosen/" 3) -eq '200') { $ready = $true; break }
        if ($pyProc.HasExited) { break }
    }
    if (-not $ready) {
        $detail = Get-LogTail @($appErr, $appOut) 12
        Fail "平台服务没有启动成功。`n$detail"
    }
    Write-Step '平台服务已启动。'

    # ---------- 6. 依次尝试隧道 ----------
    if ($Provider -eq 'auto') { $order = @('srv.us', 'cloudflared', 'tunnelmole', 'serveo') }
    else { $order = @($Provider) }
    foreach ($name in $order) {
        Write-Step "正在建立公网隧道（$name）..."
        switch ($name) {
            'srv.us' { $publicUrl = Try-SrvUs $chosen }
            'cloudflared' { $publicUrl = Try-Cloudflared $chosen }
            'tunnelmole' { $publicUrl = Try-Tunnelmole $chosen }
            'serveo' { $publicUrl = Try-Serveo $chosen }
        }
        if ($publicUrl) { break }
    }
    if (-not $publicUrl) {
        $notes = ($failNotes | ForEach-Object { "  - $_" }) -join "`n"
        Fail "所有公网隧道都没有建立成功：`n$notes`n请检查本机网络（能否访问外网/SSH 443/22 端口），或稍后重试。"
    }
    Write-Step "公网地址：$publicUrl（$tunnelKind），正在等待其可访问..."

    # ---------- 7. 等公网地址返回 200 ----------
    $reachable = $false
    for ($i = 0; $i -lt 25; $i++) {
        if ((Get-HttpCode $publicUrl 8) -eq '200') { $reachable = $true; break }
        Start-Sleep -Milliseconds 1500
    }

    # ---------- 8. 写状态文件并输出信息 ----------
    @{
        provider    = $tunnelKind
        url         = $publicUrl
        port        = $chosen
        app_pid     = $pyProc.Id
        tunnel_pid  = $(if ($tunnelProc) { $tunnelProc.Id } else { 0 })
        project     = $project
        env_root    = $envRoot
        state_dir   = $stateDir
        started_at  = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    } | ConvertTo-Json | Set-Content -Path $stateFile -Encoding UTF8

    Write-Host ""
    Write-Ok '=================================================='
    Write-Ok '  RangeLab 公网部署已就绪（后台常驻，隧道运行期间有效）'
    Write-Ok '=================================================='
    Write-Host "  公网地址（发给测试者）：$publicUrl" -ForegroundColor Cyan
    Write-Host "  本机地址：http://127.0.0.1:$chosen/"
    Write-Host "  管理员台：$publicUrl/admin/login   账号 admin / admin123"
    Write-Host "  队伍入口：$publicUrl/team/login    账号 team1/team123、team2/team123"
    Write-Host ""
    if (-not $reachable) {
        Write-Warn2 '公网地址暂时还没返回 200（隧道可能仍在生效）；可稍等片刻后在浏览器打开上面的地址验证。'
    }
    Write-Host '[RangeLab] 说明：'
    Write-Host "  - 隧道服务：$tunnelKind；公网地址由第三方隧道临时分配，重启隧道/换网络后会变化，本机需保持开机联网。"
    Write-Host '  - 平台服务与隧道已在后台运行；关闭本窗口不影响公网访问。'
    Write-Host '  - 停止公网访问：双击「停止公网部署.bat」（会同时停止本次部署的平台服务）。'
    Write-Host "  - 运行日志：$stateDir"
    Write-Host '  - 平台为课堂靶场（含故意设计的漏洞与弱口令账号），演示结束后请及时停止公网访问。'
    Write-Host ""
    if (-not $NoBrowser) {
        try { Start-Process $publicUrl } catch { }
    }
    exit 0
}
catch {
    if ($pyProc -and -not $pyProc.HasExited) { Stop-ProcessTree $pyProc.Id }
    if ($tunnelProc -and -not $tunnelProc.HasExited) { Stop-ProcessTree $tunnelProc.Id }
    try { Remove-Item $stateFile -Force -ErrorAction SilentlyContinue } catch { }
    Fail "公网部署过程中出现异常：$($_.Exception.Message)"
}
