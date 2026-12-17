# 唱歌服务（点歌）停止脚本：只杀 9881 上那个 uvicorn，不动别的 python
# 用法：powershell -ExecutionPolicy Bypass -File scripts\stop-service.ps1

param([int]$Port = 9881)

$ErrorActionPreference = "Stop"

function Get-SingPids([int]$Port) {
    $owners = @()
    Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | ForEach-Object {
        if ($owners -notcontains $_.OwningProcess) { $owners += $_.OwningProcess }
    }
    $result = @()
    foreach ($ownerPid in $owners) {
        $proc = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f $ownerPid) -ErrorAction SilentlyContinue
        if (-not $proc) { continue }
        if ($proc.Name -notmatch '^python(w)?\.exe$') { continue }
        if ($proc.CommandLine -notmatch 'uvicorn' -or $proc.CommandLine -notmatch ('--port[= ]{0}\b' -f $Port)) { continue }
        $result += $ownerPid
    }
    return $result
}

$pids = Get-SingPids -Port $Port
if (-not $pids -or $pids.Count -eq 0) {
    Write-Host ("[OK] {0} 端口上没有唱歌服务在跑" -f $Port) -ForegroundColor Green
    exit 0
}
foreach ($singPid in $pids) {
    Stop-Process -Id $singPid -Force -ErrorAction Stop
    Write-Host ("[OK] 已停止 pid {0}（端口 {1}）" -f $singPid, $Port) -ForegroundColor Green
}
exit 0
