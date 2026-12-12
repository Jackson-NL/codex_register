[CmdletBinding()]
param(
    [int]$BackendPort = 8000,
    [int]$FrontendPort = 5180,
    # 同时清理 npm/cmd 包装进程（start.ps1 以 cmd /c npm run dev 拉起前端，
    # 杀掉监听端口的 node 后，cmd/npm 中间层会残留；默认清理）
    [switch]$KeepWrappers
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSCommandPath
$LogDir = Join-Path $ProjectRoot ".runtime"

function Get-ListeningProcessIds([int]$Port) {
    @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique)
}

function Stop-PortListeners([string]$Name, [int]$Port) {
    $processIds = Get-ListeningProcessIds $Port
    if (-not $processIds.Count) {
        Write-Host "$Name : port ${Port} already free."
        return
    }
    foreach ($procId in $processIds) {
        try {
            $proc = Get-Process -Id $procId -ErrorAction SilentlyContinue
            $name = if ($proc) { $proc.ProcessName } else { "unknown" }
            Stop-Process -Id $procId -Force -ErrorAction Stop
            Write-Host "$Name : stopped pid ${procId} ($name) on port ${Port}."
        } catch {
            Write-Warning "$Name : failed to stop pid ${procId}: $($_.Exception.Message)"
        }
    }
}

function Stop-FrontendWrappers {
    # start.ps1 的前端启动链: cmd.exe -> npm -> node(vite)。杀掉监听端口的
    # node 后，上层 cmd/npm 可能残留为孤儿进程。按命令行特征清理。
    $patterns = @("npm run dev", "vite --port $FrontendPort", "vite.*--strictPort")
    $wrappers = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $cl = $_.CommandLine
        if (-not $cl) { return $false }
        $hit = $false
        foreach ($p in $patterns) { if ($cl -match [regex]::Escape($p) -or $cl -match $p) { $hit = $true } }
        $hit -and $cl -notmatch "stop\.ps1"
    })
    if (-not $wrappers.Count) {
        return
    }
    foreach ($w in $wrappers) {
        try {
            Stop-Process -Id $w.ProcessId -Force -ErrorAction Stop
            Write-Host "Frontend wrapper : stopped pid $($w.ProcessId) ($($w.Name))."
        } catch {
            # 已经随子进程退出属正常
        }
    }
}

Write-Host "Stopping OpenAI Register (backend :$BackendPort / frontend :$FrontendPort) ..."

Stop-PortListeners "Backend"  $BackendPort
Stop-PortListeners "Frontend" $FrontendPort
if (-not $KeepWrappers) {
    Stop-FrontendWrappers
}

# 复核：两个端口都必须已释放
$leftBackend  = Get-ListeningProcessIds $BackendPort
$leftFrontend = Get-ListeningProcessIds $FrontendPort
if ($leftBackend.Count -or $leftFrontend.Count) {
    throw "Ports not fully released: backend=$($leftBackend -join ',') frontend=$($leftFrontend -join ',')"
}

Write-Host "OpenAI Register stopped. Logs remain at: $LogDir"
