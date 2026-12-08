# Requires -Version 5.1
<#
.SYNOPSIS
    Antigravity Toolkit - Windows 一键交互式安装与管理向导

.DESCRIPTION
    支持零门槛交互式数字菜单，也支持命令行参数直达（适合进阶用户或自动化脚本）。
    所有增强组件均采用外挂与标准配置方式工作，不修改 Antigravity 核心安装文件。

.EXAMPLE
    .\install.ps1                       # 启动交互式菜单（推荐新手使用）
    .\install.ps1 -All                  # 一键安装全部推荐增强模块
    .\install.ps1 -Module 1             # 按编号安装指定模块（如 1, 2, 3, 4）
    .\install.ps1 -Doctor               # 运行环境与安装状态健康自检
    .\install.ps1 -Uninstall            # 卸载全部增强模块
    .\install.ps1 -Uninstall -Module 2  # 按编号单独卸载指定模块（如 1, 2, 3, 4）
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [switch]$All,

    [Parameter(Mandatory = $false)]
    [string[]]$Module,

    [Parameter(Mandatory = $false)]
    [switch]$Doctor,

    [Parameter(Mandatory = $false)]
    [switch]$Uninstall,

    [Parameter(Mandatory = $false)]
    [Alias("h")]
    [switch]$Help
)

$ErrorActionPreference = "Stop"

# Ensure UTF-8 console output so Chinese text renders cleanly
try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {
    # Ignore in non-console hosts
}

$RepoRoot = if ($PSScriptRoot) {
    $PSScriptRoot
} else {
    Split-Path -Parent $MyInvocation.MyCommand.Path
}

function Show-Usage {
    Write-Host ""
    Write-Host "Antigravity Toolkit (Windows) 使用说明" -ForegroundColor Cyan
    Write-Host "------------------------------------------------------------" -ForegroundColor DarkGray
    Write-Host "  .\install.ps1                       启动可视化数字菜单（默认推荐）"
    Write-Host "  .\install.ps1 -All                  一键安装全部推荐增强模块"
    Write-Host "  .\install.ps1 -Module 1             按编号安装指定模块 (如 1, 2, 3, 4)"
    Write-Host "  .\install.ps1 -Module 2,4           同时安装多个指定模块"
    Write-Host "  .\install.ps1 -Doctor               运行环境与安装状态自检 (Doctor)"
    Write-Host "  .\install.ps1 -Uninstall            卸载全部已安装增强模块"
    Write-Host "  .\install.ps1 -Uninstall -Module 2  单独卸载指定模块 (如 1, 2, 3, 4)"
    Write-Host "  .\install.ps1 -Help                 显示本帮助说明"
    Write-Host ""
}

function Get-PowerShellHostPath {
    $psCmd = Get-Command powershell.exe -ErrorAction SilentlyContinue
    if ($psCmd -and $psCmd.Source) {
        return $psCmd.Source
    }
    $pwshCmd = Get-Command pwsh.exe -ErrorAction SilentlyContinue
    if ($pwshCmd -and $pwshCmd.Source) {
        return $pwshCmd.Source
    }
    return "powershell.exe"
}

function Get-RealPythonExe {
    # Prefer real Python installations and skip Microsoft Store WindowsApps stub aliases
    foreach ($cmdName in @("python.exe", "python3.exe")) {
        $found = Get-Command $cmdName -All -ErrorAction SilentlyContinue | Where-Object {
            $_.Source -and ($_.Source -notlike "*\Microsoft\WindowsApps\*")
        } | Select-Object -First 1
        if ($found) {
            return $found.Source
        }
    }

    foreach ($regHive in @("HKCU:\Software\Python\PythonCore", "HKLM:\Software\Python\PythonCore")) {
        if (Test-Path $regHive) {
            $subKeys = Get-ChildItem -Path $regHive -ErrorAction SilentlyContinue | Sort-Object Name -Descending
            foreach ($key in $subKeys) {
                $installKey = Join-Path $key.PSPath "InstallPath"
                if (Test-Path $installKey) {
                    $props = Get-ItemProperty -Path $installKey -ErrorAction SilentlyContinue
                    $exe = if ($props.ExecutablePath) { $props.ExecutablePath } elseif ($props.'(default)') { Join-Path $props.'(default)' "python.exe" } else { $null }
                    if ($exe -and (Test-Path $exe) -and ($exe -notlike "*\WindowsApps\*")) {
                        return $exe
                    }
                }
            }
        }
    }

    $localAppData = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { Join-Path $env:USERPROFILE "AppData\Local" }
    $appData = if ($env:APPDATA) { $env:APPDATA } else { Join-Path $env:USERPROFILE "AppData\Roaming" }

    $searchRoots = @(
        (Join-Path $localAppData "Programs\Python"),
        (Join-Path $env:USERPROFILE "miniconda3"),
        (Join-Path $env:USERPROFILE "anaconda3"),
        (Join-Path $env:ProgramData "miniconda3"),
        (Join-Path $env:ProgramData "anaconda3"),
        (Join-Path $appData "uv\python")
    )
    foreach ($drive in @("C:", "D:", "E:")) {
        foreach ($sub in @("miniconda3", "anaconda3", "Miniconda3", "Anaconda3", "Software\miniconda3", "Software\anaconda3")) {
            $searchRoots += "$drive\$sub"
        }
    }

    foreach ($root in $searchRoots) {
        if ($root -and (Test-Path $root)) {
            $direct = Join-Path $root "python.exe"
            if (Test-Path $direct) {
                return $direct
            }
            $nested = Get-ChildItem -Path $root -Filter "python.exe" -Depth 2 -ErrorAction SilentlyContinue |
                Where-Object { $_.FullName -notlike "*\venv\*" } |
                Sort-Object FullName -Descending |
                Select-Object -First 1
            if ($nested) {
                return $nested.FullName
            }
        }
    }
    return $null
}

function Invoke-PowerShellScript {
    param(
        [Parameter(Mandatory = $true)]
        [string]$RelativePath,
        [Parameter(Mandatory = $true)]
        [string]$Title
    )

    $fullPath = Join-Path $RepoRoot $RelativePath
    if (-not (Test-Path $fullPath)) {
        Write-Host "[错误] 未找到脚本: $fullPath" -ForegroundColor Red
        Write-Host "请确认您在完整的 antigravity-toolkit 仓库目录中运行此脚本。" -ForegroundColor Yellow
        return $false
    }

    Write-Host ""
    Write-Host "============================================================" -ForegroundColor Cyan
    Write-Host ">>> 正在执行: $Title" -ForegroundColor Cyan
    Write-Host "============================================================" -ForegroundColor Cyan

    $psExe = Get-PowerShellHostPath
    & $psExe -NoProfile -ExecutionPolicy Bypass -File $fullPath | Out-Host
    $exitCode = $LASTEXITCODE

    if ($exitCode -ne 0) {
        Write-Host ""
        Write-Host "[提示] '$Title' 执行过程中返回了非零状态码 ($exitCode)。" -ForegroundColor Yellow
        Write-Host "您可以运行 .\install.ps1 -Doctor 查看详细环境诊断与修复建议。" -ForegroundColor Yellow
        return $false
    }

    Write-Host ""
    Write-Host "[完成] $Title 已执行完毕！" -ForegroundColor Green
    return $true
}

function Invoke-RuleInstaller {
    param(
        [Parameter(Mandatory = $false)]
        [switch]$UninstallMode
    )

    $ruleScript = Join-Path $RepoRoot "rules\install_rules.py"
    if (-not (Test-Path $ruleScript)) {
        Write-Host "[错误] 未找到规则安装脚本: $ruleScript" -ForegroundColor Red
        return $false
    }
    $pyExe = Get-RealPythonExe
    if (-not $pyExe) {
        Write-Host "[提示] 未检测到 Python 3，跳过精简阶段播报规则写入。" -ForegroundColor Yellow
        return $false
    }
    $title = if ($UninstallMode) { "卸载 [模块 4] 精简阶段播报全局规则 (Codex 风格)" } else { "[模块 4] 精简阶段播报全局规则 (Codex 风格)" }
    Write-Host ""
    Write-Host "============================================================" -ForegroundColor Cyan
    Write-Host ">>> 正在执行: $title" -ForegroundColor Cyan
    Write-Host "============================================================" -ForegroundColor Cyan
    $env:PYTHONDONTWRITEBYTECODE = "1"
    if ($UninstallMode) {
        & $pyExe -B $ruleScript --uninstall | Out-Host
    } else {
        & $pyExe -B $ruleScript | Out-Host
    }
    if ($LASTEXITCODE -ne 0) {
        return $false
    }
    Write-Host "[完成] $title 已执行完毕！" -ForegroundColor Green
    return $true
}

function Invoke-ModuleInstall {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Id
    )

    switch ($Id.Trim().ToLowerInvariant()) {
        { $_ -in @("1", "computer_use", "computer-use") } {
            return Invoke-PowerShellScript `
                -RelativePath "computer_use\setup_other_device.ps1" `
                -Title "[模块 1] 桌面与浏览器极速操控 (Computer Use + Chrome 直连)"
        }
        { $_ -in @("2", "close_guard", "close-guard", "task_monitor", "task-monitor") } {
            return Invoke-PowerShellScript `
                -RelativePath "close_guard\install_close_guard.ps1" `
                -Title "[模块 2] 防误关托盘守护与置顶任务监控 (Close Guard + Task HUD)"
        }
        { $_ -in @("3", "branch_conversation", "branch-conversation", "branch") } {
            return Invoke-PowerShellScript `
                -RelativePath "branch_conversation\install_branch_tool.ps1" `
                -Title "[模块 3] 历史对话分支与跨用户分享工具 (Branch & Share)"
        }
        { $_ -in @("4", "rules", "progress", "concise-progress", "concise_progress") } {
            return Invoke-RuleInstaller
        }
        default {
            Write-Host "[错误] 未知的模块标识: '$Id'。可选值为 1、2、3、4。" -ForegroundColor Red
            return $false
        }
    }
}

function Invoke-ModuleUninstall {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Id
    )

    switch ($Id.Trim().ToLowerInvariant()) {
        { $_ -in @("1", "computer_use", "computer-use") } {
            return Invoke-PowerShellScript `
                -RelativePath "computer_use\uninstall_computer_use.ps1" `
                -Title "卸载 [模块 1] 桌面与浏览器极速操控 (Computer Use)"
        }
        { $_ -in @("2", "close_guard", "close-guard", "task_monitor", "task-monitor") } {
            return Invoke-PowerShellScript `
                -RelativePath "close_guard\uninstall_close_guard.ps1" `
                -Title "卸载 [模块 2] 防误关托盘守护与置顶任务监控 (Close Guard + Task HUD)"
        }
        { $_ -in @("3", "branch_conversation", "branch-conversation", "branch") } {
            return Invoke-PowerShellScript `
                -RelativePath "branch_conversation\uninstall_branch_tool.ps1" `
                -Title "卸载 [模块 3] 历史对话分支与跨用户分享工具 (Branch & Share)"
        }
        { $_ -in @("4", "rules", "progress", "concise-progress", "concise_progress") } {
            return Invoke-RuleInstaller -UninstallMode
        }
        { $_ -in @("all", "a") } {
            return Invoke-UninstallAll
        }
        default {
            Write-Host "[错误] 未知的卸载模块标识: '$Id'。可选值为 1、2、3、4 或 all。" -ForegroundColor Red
            return $false
        }
    }
}

function Invoke-InstallAll {
    Write-Host ""
    Write-Host "即将依次为您安装全部 Antigravity 推荐增强模块..." -ForegroundColor Cyan
    $ok1 = Invoke-ModuleInstall -Id "1"
    $ok2 = Invoke-ModuleInstall -Id "2"
    $ok3 = Invoke-ModuleInstall -Id "3"
    $ok4 = Invoke-ModuleInstall -Id "4"

    Write-Host ""
    Write-Host "============================================================" -ForegroundColor Cyan
    if ($ok1 -and $ok2 -and $ok3 -and $ok4) {
        Write-Host "全部推荐优化已安装完成！" -ForegroundColor Green
        Write-Host "温馨提示：" -ForegroundColor White
        Write-Host "  1. 打开 Chrome 访问 chrome://inspect/#remote-debugging（Edge 访问 edge://inspect/#remote-debugging）并勾选 Enable remote debugging"
        Write-Host "  2. 在 Antigravity 的 MCP Servers 面板点击 Refresh 即可开始使用"
    } else {
        Write-Host "部分模块未完全成功，请查看上方提示或运行 .\install.ps1 -Doctor 进行环境自检。" -ForegroundColor Yellow
    }
    Write-Host "============================================================" -ForegroundColor Cyan
    return ($ok1 -and $ok2 -and $ok3 -and $ok4)
}

function Invoke-UninstallAll {
    Write-Host ""
    Write-Host "即将依次清理并卸载全部 Antigravity Toolkit 增强模块..." -ForegroundColor Yellow
    $u1 = Invoke-ModuleUninstall -Id "1"
    $u2 = Invoke-ModuleUninstall -Id "2"
    $u3 = Invoke-ModuleUninstall -Id "3"
    $u4 = Invoke-ModuleUninstall -Id "4"
    return ($u1 -and $u2 -and $u3 -and $u4)
}

function Invoke-Doctor {
    $doctorPath = Join-Path $RepoRoot "scripts\doctor.py"
    if (-not (Test-Path $doctorPath)) {
        Write-Host "[错误] 未找到自检脚本: $doctorPath" -ForegroundColor Red
        return $false
    }

    $pyExe = Get-RealPythonExe
    if (-not $pyExe) {
        Write-Host ""
        Write-Host "[提示] 当前系统尚未检测到可用的 Python 3 环境，无法启动详细自检脚本。" -ForegroundColor Yellow
        Write-Host "请先在 PowerShell 运行以下命令一键安装 Python 3.12（安装后重启终端）：" -ForegroundColor Cyan
        Write-Host "  winget install --id Python.Python.3.12 -e" -ForegroundColor White
        Write-Host "或前往 https://www.python.org/downloads/ 下载安装包（记得勾选 Add Python to PATH）。" -ForegroundColor White
        return $false
    }

    $env:PYTHONDONTWRITEBYTECODE = "1"
    & $pyExe -B $doctorPath | Out-Host
    return ($LASTEXITCODE -eq 0)
}

function Show-UninstallMenu {
    Write-Host ""
    Write-Host "----------------------------------------------------------------" -ForegroundColor DarkYellow
    Write-Host "  请选择要卸载的模块：" -ForegroundColor Yellow
    Write-Host "  [1] 卸载模块 1: 桌面与浏览器极速操控 (Computer Use)"
    Write-Host "  [2] 卸载模块 2: 防误关托盘守护与置顶任务监控 (Close Guard + Task HUD)"
    Write-Host "  [3] 卸载模块 3: 历史对话分支与分享工具 (Branch & Share)"
    Write-Host "  [4] 卸载模块 4: 精简阶段播报全局规则 (Codex 风格)"
    Write-Host "  [A] 卸载全部增强模块"
    Write-Host "  [B] 返回主菜单"
    Write-Host "----------------------------------------------------------------" -ForegroundColor DarkYellow

    if ([Console]::IsInputRedirected) {
        $subRaw = [Console]::In.ReadLine()
    } else {
        $subRaw = Read-Host "请输入卸载选项 [1/2/3/4/A/B]"
    }
    $subChoice = if ($null -ne $subRaw) { $subRaw.Trim().ToUpperInvariant() } else { "B" }
    switch ($subChoice) {
        "1" { [void](Invoke-ModuleUninstall -Id "1") }
        "2" { [void](Invoke-ModuleUninstall -Id "2") }
        "3" { [void](Invoke-ModuleUninstall -Id "3") }
        "4" { [void](Invoke-ModuleUninstall -Id "4") }
        "A" { [void](Invoke-UninstallAll) }
        "B" { return }
        ""  { return }
        default {
            Write-Host "[提示] 已取消卸载或未识别选项 '$subRaw'。" -ForegroundColor Gray
        }
    }
}

function Show-InteractiveMenu {
    while ($true) {
        Write-Host ""
        Write-Host "================================================================" -ForegroundColor Cyan
        Write-Host "         Antigravity Toolkit - 一键优化与安装向导 (Windows)" -ForegroundColor Cyan
        Write-Host "================================================================" -ForegroundColor Cyan
        Write-Host "  请选择要执行的操作（输入方括号内的编号或字母后按回车）：" -ForegroundColor White
        Write-Host ""
        Write-Host "  [1] 桌面与浏览器极速操控 (Computer Use + Chrome 直连)" -ForegroundColor Green
        Write-Host "      直连日常已登录浏览器、0.1秒极速看屏、微信/游戏本地 OCR 与晃动鼠标接管" -ForegroundColor DarkGray
        Write-Host "  [2] 防误关托盘守护与置顶任务监控 (Close Guard + Task HUD)" -ForegroundColor Green
        Write-Host "      防误关缩托盘 + 置顶轻透明小胶囊（实时监测主会话/Swarm/侧边聊天，托盘右键开关）" -ForegroundColor DarkGray
        Write-Host "  [3] 历史对话分支与跨用户分享工具 (Branch & Share)" -ForegroundColor Green
        Write-Host "      按项目分组管理对话，支持任意节点分叉及 .agyshare 跨机/Swarm 分享" -ForegroundColor DarkGray
        Write-Host "  [4] 精简阶段播报全局规则 (Codex 风格)" -ForegroundColor Green
        Write-Host "      简单任务静音，复杂任务仅在阶段切换附 1 句 ≤35 字进度（不覆盖现有规则）" -ForegroundColor DarkGray
        Write-Host ""
        Write-Host "  [A] 一键安装全部推荐优化" -ForegroundColor Cyan
        Write-Host "  [D] 运行环境与状态自检 (Doctor)" -ForegroundColor Yellow
        Write-Host "  [U] 卸载已安装模块 (按模块选卸 / 全卸)" -ForegroundColor DarkYellow
        Write-Host "  [Q] 退出" -ForegroundColor Gray
        Write-Host "----------------------------------------------------------------" -ForegroundColor DarkGray

        if ([Console]::IsInputRedirected) {
            $rawChoice = [Console]::In.ReadLine()
            if ($null -eq $rawChoice) {
                break
            }
        } else {
            $rawChoice = Read-Host "请输入选项 [1/2/3/4/A/D/U/Q]"
        }

        $choice = if ($null -ne $rawChoice) { $rawChoice.Trim().ToUpperInvariant() } else { "Q" }

        switch ($choice) {
            "1" { [void](Invoke-ModuleInstall -Id "1") }
            "2" { [void](Invoke-ModuleInstall -Id "2") }
            "3" { [void](Invoke-ModuleInstall -Id "3") }
            "4" { [void](Invoke-ModuleInstall -Id "4") }
            "A" { [void](Invoke-InstallAll) }
            "D" { [void](Invoke-Doctor) }
            "U" { Show-UninstallMenu }
            "Q" {
                Write-Host "已退出安装向导，祝您使用愉快！" -ForegroundColor Cyan
                break
            }
            "" {
                continue
            }
            default {
                Write-Host "[提示] 未识别的选项 '$rawChoice'，请输入 1、2、3、4、A、D、U 或 Q。" -ForegroundColor Yellow
                continue
            }
        }

        if ($choice -eq "Q") {
            break
        }

        if ([Console]::IsInputRedirected) {
            continue
        }
        Write-Host ""
        $nextAction = Read-Host "按回车键返回主菜单，或输入 Q 退出"
        if ($null -ne $nextAction -and $nextAction.Trim().ToUpperInvariant() -eq "Q") {
            Write-Host "已退出安装向导，祝您使用愉快！" -ForegroundColor Cyan
            break
        }
    }
}

# --- CLI Dispatch ---
if ($Help) {
    Show-Usage
    exit 0
}

$hasCliAction = $All -or ($Module -and $Module.Count -gt 0) -or $Doctor -or $Uninstall

if (-not $hasCliAction) {
    Show-InteractiveMenu
    exit 0
}

$overallSuccess = $true

if ($Uninstall) {
    if ($Module -and $Module.Count -gt 0) {
        foreach ($entry in $Module) {
            foreach ($subId in ($entry -split ",")) {
                if (-not [string]::IsNullOrWhiteSpace($subId)) {
                    if (-not (Invoke-ModuleUninstall -Id $subId)) {
                        $overallSuccess = $false
                    }
                }
            }
        }
    } else {
        if (-not (Invoke-UninstallAll)) {
            $overallSuccess = $false
        }
    }
} else {
    if ($All) {
        if (-not (Invoke-InstallAll)) {
            $overallSuccess = $false
        }
    }

    if ($Module -and $Module.Count -gt 0) {
        foreach ($entry in $Module) {
            foreach ($subId in ($entry -split ",")) {
                if (-not [string]::IsNullOrWhiteSpace($subId)) {
                    if (-not (Invoke-ModuleInstall -Id $subId)) {
                        $overallSuccess = $false
                    }
                }
            }
        }
    }
}

if ($Doctor) {
    if (-not (Invoke-Doctor)) {
        $overallSuccess = $false
    }
}

if (-not $overallSuccess) {
    exit 1
}
exit 0
