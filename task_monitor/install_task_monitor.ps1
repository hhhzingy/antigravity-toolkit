# Requires -Version 5.1
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

function Find-RealPythonw {
    foreach ($name in @("pythonw.exe", "python.exe")) {
        $cmds = Get-Command $name -All -ErrorAction SilentlyContinue | Where-Object {
            $_.Source -and ($_.Source -notlike "*\Microsoft\WindowsApps\*")
        }
        foreach ($c in $cmds) {
            $pw = Join-Path (Split-Path -Parent $c.Source) "pythonw.exe"
            if (Test-Path $pw) { return $pw }
        }
    }
    foreach ($hive in @("HKCU:\Software\Python\PythonCore", "HKLM:\Software\Python\PythonCore")) {
        if (Test-Path $hive) {
            foreach ($k in (Get-ChildItem $hive -ErrorAction SilentlyContinue | Sort-Object Name -Descending)) {
                $ip = Join-Path $k.PSPath "InstallPath"
                if (Test-Path $ip) {
                    $p = (Get-ItemProperty $ip -ErrorAction SilentlyContinue).'(default)'
                    if ($p) {
                        $pw = Join-Path $p "pythonw.exe"
                        if ((Test-Path $pw) -and ($pw -notlike "*\WindowsApps\*")) { return $pw }
                    }
                }
            }
        }
    }
    foreach ($root in @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python"),
        (Join-Path $env:USERPROFILE "anaconda3"),
        (Join-Path $env:USERPROFILE "miniconda3"),
        "D:\Software\anaconda3",
        "D:\Software\miniconda3",
        "C:\ProgramData\anaconda3",
        "C:\ProgramData\miniconda3"
    )) {
        if ($root -and (Test-Path $root)) {
            $direct = Join-Path $root "pythonw.exe"
            if (Test-Path $direct) { return $direct }
            $sub = Get-ChildItem $root -Filter "pythonw.exe" -Depth 2 -ErrorAction SilentlyContinue |
                Where-Object { $_.FullName -notlike "*\venv\*" } | Select-Object -First 1
            if ($sub) { return $sub.FullName }
        }
    }
    return $null
}

$Pythonw = Find-RealPythonw
if (-not $Pythonw) {
    throw "未找到可用的 pythonw.exe，请先安装 Python 3.10+ (winget install Python.Python.3.12)。"
}
$PythonExe = Join-Path (Split-Path -Parent $Pythonw) "python.exe"

# 1. Deploy task_monitor.py into ~/mcp-gui-workspace/antigravity-task-monitor
$TargetDir = Join-Path $env:USERPROFILE "mcp-gui-workspace\antigravity-task-monitor"
New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null
$SrcPy = Join-Path $ScriptDir "task_monitor.py"
$DstPy = Join-Path $TargetDir "task_monitor.py"

# Gracefully stop any older running Task Monitor instance only (never touches Antigravity or Close Guard!)
if (Test-Path $DstPy) {
    try {
        & $PythonExe $DstPy --quit 2>$null | Out-Null
        Start-Sleep -Milliseconds 350
    } catch {}
}

if ($SrcPy -ne $DstPy) {
    Copy-Item -Force $SrcPy $DstPy
}

# 2. Register Windows logon auto-start (HKCU Run)
$RunKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
if (-not (Test-Path $RunKey)) {
    New-Item -Path $RunKey -Force | Out-Null
}
$LaunchCmd = "`"$Pythonw`" `"$DstPy`""
Set-ItemProperty -Path $RunKey -Name "AntigravityTaskMonitor" -Value $LaunchCmd

# 3. Launch via Windows Task Scheduler (Interactive token) so that even when installed inside
# an AI Agent's sandboxed terminal / Job Object (exebox-*), pythonw.exe runs natively on
# WinSta0\Default and permanently survives after the command exits!
$LaunchedViaTask = $false
try {
    $Action = New-ScheduledTaskAction -Execute $Pythonw -Argument "`"$DstPy`"" -WorkingDirectory $TargetDir
    $Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName "AntigravityTaskMonitor" -Action $Action -Trigger $Trigger -Settings $Settings -Force -ErrorAction Stop | Out-Null
    Start-ScheduledTask -TaskName "AntigravityTaskMonitor" -ErrorAction Stop
    Start-Sleep -Milliseconds 900
    $RunningProc = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -like "*task_monitor.py*"
    }
    if ($RunningProc) {
        $LaunchedViaTask = $true
    }
} catch {}

if (-not $LaunchedViaTask) {
    Start-Process -FilePath $Pythonw -ArgumentList "`"$DstPy`"" -WorkingDirectory $TargetDir
}

Write-Host "Antigravity 置顶任务监控浮窗已安装并常驻启动！" -ForegroundColor Green
Write-Host " - 程序路径  : $DstPy"
Write-Host " - 开机自启  : HKCU\Software\Microsoft\Windows\CurrentVersion\Run\AntigravityTaskMonitor"
Write-Host " - 使用提示  : 浮窗默认停靠在屏幕右下角，支持自由拖拽、单击展开任务卡片、右键调整透明度/切换主题。"
