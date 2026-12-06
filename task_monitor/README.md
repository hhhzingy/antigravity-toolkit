# 置顶任务状态悬浮监控 (`task_monitor`)

为 Google Antigravity 提供一颗**全系统置顶的极简悬浮胶囊（Always-on-Top HUD）**，让你在切去写文档、看浏览器、画 CAD 或把 Antigravity 收进托盘时，一眼看清哪些对话**正在运行**、哪些**在后台执行（Swarm / 子代理 / 后台任务）**、哪些**刚刚运行完毕**！

> 返回主目录总览：[../README.md](../README.md) · English Overview: [../README_EN.md](../README_EN.md)

---

## 一、核心体验

- **极简置顶胶囊（零打扰、零抢焦点）**：
  - 平时安静停靠在屏幕右下角，按需显示 `N 运行 · M 后台 · ✓ K`（全空闲时自动降透明度变浅，悬停恢复清晰）；
  - 可自由拖拽到屏幕任意位置并自动记忆坐标，支持深色/浅色主题右键切换；
  - Windows 11 原生硬件圆角 + `WS_EX_NOACTIVATE` + `WS_EX_TOOLWINDOW`（不占任务栏、不进 `Alt+Tab`、弹出与刷新绝不抢你当前的输入焦点）。
- **三态精准区分 + Swarm/子任务聚合**：
  - **正在运行**：实时显示正在输出/执行工具的主会话，并自动把活跃的 Swarm 成员 / 子代理折叠聚合为 `+N 子任务`；
  - **后台执行**：自动捕获主对话已空闲但后台仍有守护/定时/子任务运行（`not_fully_idle = 1`）的会话；
  - **运行完毕**：检测到任务从运行/后台变为完成时（含防抖避免轮间误报），胶囊**绿点高亮 + 数字提示**，并贴着胶囊弹出一个 **2 秒自动消失的轻量气泡（无提示音，不打扰）**。
- **点击任意任务或气泡，一键直达对应对话**：
  - 直接复用零坐标 `Ctrl+K` / `Cmd+K` 会话跳转，点击哪条就切进哪条对话，并自动清除该条未读绿标。
- **0 Token 消耗 · 近似 0.0% 空闲 CPU**：
  - 严格以 SQLite 只读模式（`?mode=ro`）读取本地会话索引，并先校验 `-wal` 文件修改时间——无变化时完全不查库，绝不锁表、绝不影响运行中的 AI 任务。

---

## 二、一键安装与卸载

> 你也可以直接在仓库根目录运行 `./install.ps1 -Module 4`（Windows）或 `bash ./install.sh --module 4`（macOS / Linux）。

### Windows 10 / 11

```powershell
# 一键安装并立即启动置顶胶囊（同时注册开机自启）
powershell -ExecutionPolicy Bypass -File .\task_monitor\install_task_monitor.ps1

# 卸载并停止监控
powershell -ExecutionPolicy Bypass -File .\task_monitor\uninstall_task_monitor.ps1
```

### macOS & Linux

```bash
# 一键安装（macOS 注册 LaunchAgent，Linux 桌面注册自启，Headless SSH 支持终端 --watch）
bash ./task_monitor/install_task_monitor.sh

# 卸载并停止监控
bash ./task_monitor/uninstall_task_monitor.sh
```

---

## 三、常用命令

```powershell
# 显示/隐藏切换（与 Close Guard 托盘右键菜单联动）
pythonw "$env:USERPROFILE\mcp-gui-workspace\antigravity-task-monitor\task_monitor.py" --toggle

# 命令行单次快照 / JSON 输出（适合 SSH 终端或脚本）
python "$env:USERPROFILE\mcp-gui-workspace\antigravity-task-monitor\task_monitor.py" --once
python "$env:USERPROFILE\mcp-gui-workspace\antigravity-task-monitor\task_monitor.py" --once --json

# 终端实时看板模式（适合无头 SSH 服务器）
python "$env:USERPROFILE\mcp-gui-workspace\antigravity-task-monitor\task_monitor.py" --watch
```
