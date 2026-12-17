# 唱歌服务（点歌）启动脚本：监听 127.0.0.1:9881，由 SSH 反向隧道转给 AstrBot 那边
# 幂等：端口上已经在跑就直接退出，定时任务和手动调用都走这里
# 用法：powershell -ExecutionPolicy Bypass -File scripts\start-service.ps1

param(
    [int]$Port = 9881,
    [string]$Python = ""
)

$ErrorActionPreference = "Stop"
$Root = Split-Path $PSScriptRoot -Parent
$LogDir = Join-Path $Root "logs"
$OutLog = Join-Path $LogDir ("sing-{0}.out.log" -f $Port)
$ErrLog = Join-Path $LogDir ("sing-{0}.err.log" -f $Port)

if (-not $Python) { $Python = $env:SING_PYTHON }
if (-not $Python) {
    $candidates = @(
        "G:\新建文件夹\TTS-RVC-昔涟发布包\TTS-RVC-昔涟发布包\runtime\.venv\Scripts\python.exe",
        "C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
    )
    foreach ($cand in $candidates) {
        if (Test-Path -LiteralPath $cand) { $Python = $cand; break }
    }
}
if (-not $Python -or -not (Test-Path -LiteralPath $Python)) {
    Write-Host "[!] 找不到可用的 python，可用 SING_PYTHON 环境变量指定" -ForegroundColor Yellow
    exit 1
}

function Test-SingHealth {
    try {
        $resp = Invoke-WebRequest -Uri ("http://127.0.0.1:{0}/health" -f $Port) -TimeoutSec 3 -UseBasicParsing
        return ($resp.StatusCode -eq 200 -and $resp.Content -like "*sing-service*")
    } catch {
        return $false
    }
}

if (Test-SingHealth) {
    Write-Host ("[OK] 唱歌服务已在 {0} 端口运行，跳过启动" -f $Port) -ForegroundColor Green
    exit 0
}

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$uvArgs = @("-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", "$Port", "--log-level", "info")
$proc = Start-Process -FilePath $Python -ArgumentList $uvArgs -WorkingDirectory $Root `
    -WindowStyle Hidden -RedirectStandardOutput $OutLog -RedirectStandardError $ErrLog -PassThru
Write-Host ("[..] 已拉起 uvicorn（pid {0}），等健康检查…" -f $proc.Id) -ForegroundColor Cyan

for ($i = 0; $i -lt 40; $i++) {
    Start-Sleep -Milliseconds 500
    if (Test-SingHealth) {
        Write-Host ("[OK] 唱歌服务就绪：http://127.0.0.1:{0}/health" -f $Port) -ForegroundColor Green
        exit 0
    }
    if ($proc.HasExited -and $proc.ExitCode -ne 0) { break }
}

Write-Host ("[!] 启动失败，看日志：{0} / {1}" -f $OutLog, $ErrLog) -ForegroundColor Red
exit 1
