# Requires -Version 5.1
$ErrorActionPreference = "SilentlyContinue"

$TargetDir = Join-Path $env:USERPROFILE "mcp-gui-workspace\antigravity-task-monitor"
$DstPy = Join-Path $TargetDir "task_monitor.py"

# 1. Cleanly stop running Task Monitor via IPC (never touches Antigravity or other Python apps)
if (Test-Path $DstPy) {
    $py = Get-Command "python.exe" -All -ErrorAction SilentlyContinue | Where-Object {
        $_.Source -and ($_.Source -notlike "*\Microsoft\WindowsApps\*")
    } | Select-Object -First 1
    if ($py) {
        & $py.Source $DstPy --quit 2>$null | Out-Null
        Start-Sleep -Milliseconds 350
    }
}

# 2. Remove ScheduledTask and logon auto-start registry entry
try {
    Unregister-ScheduledTask -TaskName "AntigravityTaskMonitor" -Confirm:$false -ErrorAction SilentlyContinue
} catch {}
$RunKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
if (Test-Path $RunKey) {
    Remove-ItemProperty -Path $RunKey -Name "AntigravityTaskMonitor" -ErrorAction SilentlyContinue
}

# 3. Remove deployed files
if (Test-Path $TargetDir) {
    Remove-Item -Recurse -Force $TargetDir -ErrorAction SilentlyContinue
}

Write-Host "Antigravity 置顶任务监控浮窗已卸载清理完毕。" -ForegroundColor Yellow
