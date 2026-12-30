@echo off
setlocal
set "BM_BAT=%~f0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$code = [System.IO.File]::ReadAllText($env:BM_BAT, [System.Text.UTF8Encoding]::new($false)); $marker = '#===' + 'BM_PS_START==='; $idx = $code.IndexOf($marker); if ($idx -lt 0) { throw 'Bootstrap marker missing' }; & ([ScriptBlock]::Create($code.Substring($idx + $marker.Length))) @args" -- %*
set "BM_EC=%ERRORLEVEL%"
endlocal & exit /b %BM_EC%
#===BM_PS_START===
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$CliArgs
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

# --- 基本設定（透過原生 UTF-16 路徑，徹底免疫繁體中文路徑編碼問題） ---
$ProjectDir = Split-Path -Parent $env:BM_BAT
Set-Location -LiteralPath $ProjectDir

$AppName   = "紫韻烘焙 BakeryMIS"
$AppPort   = 5000
$AppUrl    = "http://127.0.0.1:$AppPort"
$HealthUrl = "$AppUrl/api/health"
$PidFile   = Join-Path $ProjectDir ".bakery_server.pid"
$LogFile   = Join-Path $ProjectDir "server.log"
$ErrFile   = Join-Path $ProjectDir "server.err.log"
$AppScript = Join-Path $ProjectDir "app.py"
$ReqFile   = Join-Path $ProjectDir "requirements.txt"

$env:PYTHONUTF8       = "1"
$env:PYTHONIOENCODING = "utf-8"

# 過濾掉 CMD 傳遞進來的 "--" 分隔符
$ArgsList = @()
foreach ($a in $CliArgs) {
    if ($a -ne "--" -and -not [string]::IsNullOrWhiteSpace($a)) {
        $ArgsList += $a
    }
}
$Action = if ($ArgsList.Count -ge 1) { $ArgsList[0].ToLowerInvariant() } else { "" }
$Option = if ($ArgsList.Count -ge 2) { $ArgsList[1].ToLowerInvariant() } else { "" }

# --- 函式：尋找可用之 Python 3.8+ 執行檔（避開 WindowsApps 空殼捷徑） ---
function Find-PythonExe {
    foreach ($cmdName in @("python", "python3")) {
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -and ($cmd.Source -notlike "*\WindowsApps\*")) {
            $prevPref = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            try {
                & $cmd.Source -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)" 2>$null | Out-Null
                if ($LASTEXITCODE -eq 0) { return $cmd.Source }
            } catch {} finally {
                $ErrorActionPreference = $prevPref
            }
        }
    }

    $pyLauncher = Get-Command "py" -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        try {
            $exe = (& $pyLauncher.Source -3 -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1).Trim()
            if ($exe -and (Test-Path -LiteralPath $exe)) { return $exe }
        } catch {}
    }

    $candidates = @(
        "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python310\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python39\python.exe",
        "C:\Python313\python.exe",
        "C:\Python312\python.exe",
        "C:\Python311\python.exe",
        "C:\Python310\python.exe"
    )
    foreach ($p in $candidates) {
        if (Test-Path -LiteralPath $p) { return $p }
    }

    return $null
}

# --- 函式：檢查並自動安裝 requirements.txt ---
function Ensure-Dependencies {
    param([string]$PythonExe)
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $PythonExe -c "import flask, werkzeug" 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { return $true }

        Write-Host "[安裝] 偵測到尚未安裝 Flask，正在安裝 requirements.txt..." -ForegroundColor Yellow
        & $PythonExe -m pip install -r $ReqFile
        if ($LASTEXITCODE -ne 0) {
            Write-Host "[錯誤] 套件安裝失敗，請確認網路連線或手動執行 pip install -r requirements.txt" -ForegroundColor Red
            return $false
        }
        return $true
    } finally {
        $ErrorActionPreference = $prevPref
    }
}

# --- 函式：取得目前佔用 5000 Port 或 PID 檔記錄的執行中行程清單 ---
function Get-ServicePids {
    $pids = New-Object System.Collections.Generic.HashSet[int]

    try {
        $conns = Get-NetTCPConnection -LocalPort $AppPort -State Listen -ErrorAction SilentlyContinue
        foreach ($c in $conns) {
            if ($c.OwningProcess -gt 0) { [void]$pids.Add([int]$c.OwningProcess) }
        }
    } catch {
        $lines = netstat -ano 2>$null | Select-String ":$AppPort\s+.*LISTENING\s+(\d+)"
        foreach ($m in $lines) {
            $procId = [int]$m.Matches[0].Groups[1].Value
            if ($procId -gt 0) { [void]$pids.Add($procId) }
        }
    }

    if (Test-Path -LiteralPath $PidFile) {
        $raw = (Get-Content -LiteralPath $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($raw -and ($raw.Trim() -match "^\d+$")) {
            $savedPid = [int]$raw.Trim()
            $proc = Get-Process -Id $savedPid -ErrorAction SilentlyContinue
            if ($proc) {
                [void]$pids.Add($savedPid)
            } elseif ($pids.Count -eq 0) {
                Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
            }
        }
    }

    return @($pids)
}

# --- 函式：檢查健康狀態端點 ---
function Test-ServiceHealth {
    try {
        $resp = Invoke-WebRequest -Uri $HealthUrl -UseBasicParsing -TimeoutSec 2
        return ($resp.StatusCode -eq 200)
    } catch {
        return $false
    }
}

# --- 動作：背景啟動服務 (start) ---
function Start-BakeryService {
    param([bool]$OpenBrowser = $true)

    $running = Get-ServicePids
    if ($running.Count -gt 0) {
        Write-Host "[資訊] $AppName 服務已在執行中（PID: $($running -join ', ')，網址：$AppUrl）。" -ForegroundColor Cyan
        if ($OpenBrowser) { Start-Process $AppUrl }
        return 0
    }

    if (-not (Test-Path -LiteralPath $AppScript)) {
        Write-Host "[錯誤] 找不到主程式：$AppScript" -ForegroundColor Red
        return 1
    }

    $py = Find-PythonExe
    if (-not $py) {
        Write-Host "[錯誤] 找不到可用的 Python 3.8+ 環境！" -ForegroundColor Red
        Write-Host "請至 https://www.python.org/downloads/ 下載安裝，並勾選「Add python.exe to PATH」。"
        return 1
    }

    if (-not (Ensure-Dependencies -PythonExe $py)) {
        return 1
    }

    Write-Host "[啟動] 使用 Python：$py"
    Write-Host "[啟動] 專案目錄：$ProjectDir"
    Write-Host "[啟動] 正在背景啟動 $AppName 網路服務（$AppUrl）..."

    $proc = Start-Process -FilePath $py `
        -ArgumentList @("app.py") `
        -WorkingDirectory $ProjectDir `
        -WindowStyle Hidden `
        -RedirectStandardOutput $LogFile `
        -RedirectStandardError $ErrFile `
        -PassThru

    Set-Content -LiteralPath $PidFile -Value $proc.Id -Encoding ASCII

    $ready = $false
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 500
        if ($proc.HasExited) { break }
        if (Test-ServiceHealth) {
            $ready = $true
            break
        }
    }

    if ($ready) {
        Write-Host "[成功] $AppName 網路服務已啟動！" -ForegroundColor Green
        Write-Host "       PID ：$($proc.Id)"
        Write-Host "       網址：$AppUrl"
        Write-Host "       日誌：$ErrFile"
        if ($OpenBrowser) {
            Write-Host "[開啟] 正在開啟預設瀏覽器..."
            Start-Process $AppUrl
        }
        return 0
    } else {
        Write-Host "[錯誤] 服務啟動失敗或逾時，請查看錯誤日誌：" -ForegroundColor Red
        if (Test-Path -LiteralPath $ErrFile) {
            Get-Content -LiteralPath $ErrFile -Encoding UTF8 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host "  $_" }
        }
        if (Test-Path -LiteralPath $PidFile) {
            Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
        }
        return 1
    }
}

# --- 動作：關閉服務 (stop) ---
function Stop-BakeryService {
    $pids = Get-ServicePids
    if ($pids.Count -eq 0) {
        Write-Host "[資訊] 目前沒有執行中的 $AppName 網路服務（Port $AppPort 未開啟）。" -ForegroundColor Cyan
        if (Test-Path -LiteralPath $PidFile) {
            Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
        }
        return 0
    }

    foreach ($procId in $pids) {
        try {
            Stop-Process -Id $procId -Force -ErrorAction Stop
            Write-Host "[關閉] 已終止服務行程（PID: $procId）。" -ForegroundColor Yellow
        } catch {
            & taskkill /PID $procId /T /F *> $null
            Write-Host "[關閉] 已強制清理服務行程樹（PID: $procId）。" -ForegroundColor Yellow
        }
    }

    if (Test-Path -LiteralPath $PidFile) {
        Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
    }

    Start-Sleep -Milliseconds 600
    $remain = Get-ServicePids
    if ($remain.Count -eq 0) {
        Write-Host "[成功] $AppName 網路服務已完整關閉。" -ForegroundColor Green
        return 0
    } else {
        Write-Host "[警告] Port $AppPort 仍有殘留行程（PID: $($remain -join ', ')），請確認管理員權限。" -ForegroundColor Red
        return 1
    }
}

# --- 動作：查詢服務狀態 (status) ---
function Show-BakeryStatus {
    $pids = Get-ServicePids
    Write-Host "------------------------------------------------------------"
    Write-Host "  服務名稱：$AppName"
    Write-Host "  專案路徑：$ProjectDir"
    Write-Host "  服務網址：$AppUrl"
    if ($pids.Count -gt 0) {
        Write-Host "  執行狀態：[執行中] PID = $($pids -join ', ')" -ForegroundColor Green
        if (Test-ServiceHealth) {
            Write-Host "  健康檢查：[正常] HTTP 200 ($HealthUrl)" -ForegroundColor Green
        } else {
            Write-Host "  健康檢查：[無回應]" -ForegroundColor Yellow
        }
    } else {
        Write-Host "  執行狀態：[已停止]" -ForegroundColor Yellow
    }
    Write-Host "------------------------------------------------------------"

    if (Test-Path -LiteralPath $ErrFile) {
        $tail = Get-Content -LiteralPath $ErrFile -Encoding UTF8 -Tail 5 -ErrorAction SilentlyContinue
        if ($tail) {
            Write-Host "最近服務日誌（server.err.log 最後 5 行）："
            $tail | ForEach-Object { Write-Host "  $_" }
        }
    }
    return 0
}

# --- 動作：前景模式啟動 (fg / foreground) ---
function Start-ForegroundService {
    $running = Get-ServicePids
    if ($running.Count -gt 0) {
        Write-Host "[提示] 目前已有背景服務執行中（PID: $($running -join ', ')），請先執行 stop 關閉後再使用前景模式。" -ForegroundColor Yellow
        return 1
    }

    $py = Find-PythonExe
    if (-not $py) {
        Write-Host "[錯誤] 找不到可用的 Python 3.8+ 環境！" -ForegroundColor Red
        return 1
    }
    if (-not (Ensure-Dependencies -PythonExe $py)) { return 1 }

    Write-Host "[啟動] 前景模式啟動 $AppName（按 Ctrl+C 即可停止服務）..." -ForegroundColor Green
    Start-Job -ScriptBlock {
        param($u)
        Start-Sleep -Seconds 2
        Start-Process $u
    } -ArgumentList $AppUrl | Out-Null

    & $py $AppScript
    return $LASTEXITCODE
}

# --- 動作：顯示指令說明 (help) ---
function Show-Usage {
    Write-Host "$AppName 服務管理工具（CMD 與 PowerShell 皆適用）" -ForegroundColor Cyan
    Write-Host ""
    Write-Host "用法："
    Write-Host "  CMD        : run.bat [start | stop | restart | status | fg | help]"
    Write-Host "  PowerShell : .\run.bat [start | stop | restart | status | fg | help]"
    Write-Host ""
    Write-Host "選項說明："
    Write-Host "  (無參數)              開啟互動式選單（可直接切換啟動／關閉）"
    Write-Host "  start                 背景啟動網路服務並開啟瀏覽器"
    Write-Host "  start --no-browser    背景啟動網路服務（不自動開啟瀏覽器）"
    Write-Host "  stop                  安全關閉執行中之網路服務"
    Write-Host "  restart               重新啟動網路服務"
    Write-Host "  status                查詢目前執行狀態、PID 與近期日誌"
    Write-Host "  fg / foreground       前景模式執行（直接顯示 Flask 輸出，Ctrl+C 停止）"
    return 0
}

# --- 互動式選單（雙擊或無參數執行） ---
function Show-InteractiveMenu {
    while ($true) {
        try { Clear-Host } catch {}
        $pids = Get-ServicePids
        Write-Host "============================================================" -ForegroundColor Magenta
        Write-Host "  $AppName 網路服務管理工具（CMD / PowerShell 通用）" -ForegroundColor Magenta
        Write-Host "============================================================" -ForegroundColor Magenta
        Write-Host "  專案路徑：$ProjectDir"
        Write-Host "  服務網址：$AppUrl"
        if ($pids.Count -gt 0) {
            Write-Host "  目前狀態：[執行中] PID = $($pids -join ', ')" -ForegroundColor Green
        } else {
            Write-Host "  目前狀態：[已停止]" -ForegroundColor Yellow
        }
        Write-Host "============================================================"
        Write-Host "  [1] 啟動網路服務 (Start) 並開啟瀏覽器"
        Write-Host "  [2] 關閉網路服務 (Stop)"
        Write-Host "  [3] 重新啟動服務 (Restart)"
        Write-Host "  [4] 查看服務狀態與近期日誌 (Status)"
        Write-Host "  [5] 前景模式執行 (Foreground，Ctrl+C 停止)"
        Write-Host "  [6] 僅開啟瀏覽器 ($AppUrl)"
        Write-Host "  [0] 離開 (Exit)"
        Write-Host "============================================================"
        $choice = (Read-Host "請輸入選項 [0-6] 並按 Enter").Trim()

        switch ($choice) {
            "1" { Write-Host ""; [void](Start-BakeryService -OpenBrowser $true);  Write-Host ""; Read-Host "按 Enter 返回選單" | Out-Null }
            "2" { Write-Host ""; [void](Stop-BakeryService);                       Write-Host ""; Read-Host "按 Enter 返回選單" | Out-Null }
            "3" { Write-Host ""; [void](Stop-BakeryService); [void](Start-BakeryService -OpenBrowser $true); Write-Host ""; Read-Host "按 Enter 返回選單" | Out-Null }
            "4" { Write-Host ""; [void](Show-BakeryStatus);                        Write-Host ""; Read-Host "按 Enter 返回選單" | Out-Null }
            "5" { Write-Host ""; [void](Start-ForegroundService);                  Write-Host ""; Read-Host "按 Enter 返回選單" | Out-Null }
            "6" { Start-Process $AppUrl }
            "0" { return 0 }
            default {
                Write-Host "[提示] 無效的選項，請輸入 0 到 6。" -ForegroundColor Yellow
                Start-Sleep -Seconds 1
            }
        }
    }
}

# --- 主流程分派 ---
$openBrowser = ($Option -ne "--no-browser")
switch ($Action) {
    ""           { exit (Show-InteractiveMenu) }
    "start"      { exit (Start-BakeryService -OpenBrowser $openBrowser) }
    "stop"       { exit (Stop-BakeryService) }
    "restart"    {
        [void](Stop-BakeryService)
        exit (Start-BakeryService -OpenBrowser $openBrowser)
    }
    "status"     { exit (Show-BakeryStatus) }
    "fg"         { exit (Start-ForegroundService) }
    "foreground" { exit (Start-ForegroundService) }
    "help"       { exit (Show-Usage) }
    "-h"         { exit (Show-Usage) }
    "--help"     { exit (Show-Usage) }
    "/?"         { exit (Show-Usage) }
    default {
        Write-Host "[錯誤] 不支援的指令：$Action" -ForegroundColor Red
        Write-Host ""
        exit (Show-Usage)
    }
}
