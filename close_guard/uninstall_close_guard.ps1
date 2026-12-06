# Requires -Version 5.1
$ErrorActionPreference = "SilentlyContinue"

# 1. Remove HKCU Run autostart & Scheduled Task (including any legacy TaskMonitor entry)
Remove-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" -Name "AntigravityCloseGuard"
Remove-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" -Name "AntigravityTaskMonitor"
Unregister-ScheduledTask -TaskName "AntigravityCloseGuard" -Confirm:$false -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName "AntigravityTaskMonitor" -Confirm:$false -ErrorAction SilentlyContinue

# 2. Gracefully notify Close Guard hidden window on WinSta0\Default first so any hidden Antigravity windows pop back onto screen
try {
    Add-Type -Namespace CloseGuardUninstaller -Name Win32 -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode)]
public static extern System.IntPtr OpenDesktopW(string lpszDesktop, uint dwFlags, bool fInherit, uint dwDesiredAccess);
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern bool SetThreadDesktop(System.IntPtr hDesktop);
[System.Runtime.InteropServices.DllImport("user32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode)]
public static extern System.IntPtr FindWindowW(string lpClassName, string lpWindowName);
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern bool PostMessageW(System.IntPtr hWnd, uint Msg, System.IntPtr wParam, System.IntPtr lParam);
'@
    $hDesk = [CloseGuardUninstaller.Win32]::OpenDesktopW("Default", 0, $false, 0x01FF)
    if ($hDesk -ne [System.IntPtr]::Zero) {
        [void][CloseGuardUninstaller.Win32]::SetThreadDesktop($hDesk)
    }
    $ExistingHwnd = [CloseGuardUninstaller.Win32]::FindWindowW("AntigravityCloseGuardHiddenWnd", $null)
    if ($ExistingHwnd -ne [System.IntPtr]::Zero) {
        [void][CloseGuardUninstaller.Win32]::PostMessageW($ExistingHwnd, 0x0010, [System.IntPtr]::Zero, [System.IntPtr]::Zero)
        Start-Sleep -Milliseconds 400
    }
    $ExistingTmHwnd = [CloseGuardUninstaller.Win32]::FindWindowW("AntigravityTaskMonitorHiddenWnd", $null)
    if ($ExistingTmHwnd -ne [System.IntPtr]::Zero) {
        [void][CloseGuardUninstaller.Win32]::PostMessageW($ExistingTmHwnd, 0x0010, [System.IntPtr]::Zero, [System.IntPtr]::Zero)
        Start-Sleep -Milliseconds 250
    }
} catch {}

# 3. Stop any remaining pythonw instance of antigravity_close_guard.pyw or task_monitor.py
Get-CimInstance Win32_Process | Where-Object {
    $_.Name -match '^pythonw?\.exe$' -and ($_.CommandLine -like "*antigravity_close_guard.pyw*" -or $_.CommandLine -like "*task_monitor.py*")
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force
}

# 4. Remove deployed script directory
$TargetDir = Join-Path $env:USERPROFILE "mcp-gui-workspace\antigravity-close-guard"
if (Test-Path $TargetDir) {
    Remove-Item -Recurse -Force $TargetDir
}
$LegacyTmDir = Join-Path $env:USERPROFILE "mcp-gui-workspace\antigravity-task-monitor"
if (Test-Path $LegacyTmDir) {
    Remove-Item -Recurse -Force $LegacyTmDir
}

Write-Host "Antigravity 防误关托盘守护与置顶任务监控浮窗已停止并彻底卸载清理完毕。" -ForegroundColor Yellow
