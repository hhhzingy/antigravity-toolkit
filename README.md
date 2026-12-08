# Antigravity Toolkit

**让 Google Antigravity 更顺手、更安心的模块化实用增强工具集（全平台支持 Windows · macOS · Linux，自动适配 App 2.0 · Antigravity IDE · `agy` CLI）**

简体中文 | **[English](./README_EN.md)** · [🤖 懒人模式](#-懒人模式直接让-antigravity-自己读仓库自己装推荐) · [✨ 功能模块一览](#-功能模块一览) · [🚀 手动快速上手](#-手动快速上手) · [📖 日常使用与卸载](#-日常使用与卸载) · [❓ 常见问题](#-常见问题排查-faq) · [🤝 参与贡献](./CONTRIBUTING.md)

> 💡 **零侵入官方核心文件 · 官方自动更新不失效 · 模块按需选装 · 随时干净卸载**

---

## 👋 为什么做这个工具集？

日常高频使用 Google Antigravity 时，很多朋友都会遇到这些卡手瞬间：

- **操控网页总丢登录、看桌面又慢又抢鼠标**：默认新开空白浏览器得重新扫码，桌面截图慢、微信/游戏/远程桌面识别不准，想自己动下鼠标还要干等。
- **随手点错 `✕` 或按 `Alt+F4`，跑了一半的任务直接中断**：只是想收起窗口让桌面清爽一点，结果整个程序退出，后台正在干活的 Agent 瞬间断连。
- **长对话聊到一半想换思路，却没法从中间某轮“读档分叉”**：原生分屏只能开空白新对话，无法把前几轮讨论好的上下文带过去。
- **持续扩展的实用工具箱**：围绕真实高频痛点模块化演进，既可一键全装，也可只挑需要的功能单独启用。

---

## 🤖 懒人模式：直接让 Antigravity 自己读仓库、自己装（推荐）

在 Agent 时代，你不需要自己背命令、也不需要告诉 AI 你用的是 Windows、macOS 还是 Linux，或是装了桌面端、IDE 还是 `agy` CLI——**直接把下面这段话复制进任意 Antigravity 对话框（含 `agy` 终端）**，内置的 [`AGENTS.md`](./AGENTS.md) 与 [`doctor.py`](./scripts/doctor.py) 会自动探测你的系统与已安装版本并完成适配：

```text
请读取 https://github.com/hhhzingy/antigravity-toolkit ，自动检测我的系统与已安装的 Antigravity 版本完成优化安装并自检；如果有需要我选择或手动点一下开关的步骤，直接用简单的话告诉我。
```

- **选装、排障、卸载也只需一句话**：只想装某几个功能、遇到报错或日后想卸载？直接用大白话告诉你的 Agent 即可（例如：`“只帮我装防误关托盘和对话分支”` 或 `“帮我卸载 antigravity-toolkit 里的托盘守护”`）。

---

## ✨ 功能模块一览

| 模块 | 解决痛点 | 核心体验 | 详细说明 |
| :--- | :--- | :--- | :--- |
| **⚡ 桌面与浏览器极速控制**<br>`computer_use` | 新开空白浏览器丢登录、看屏慢、特殊窗口点不准、抢鼠标控制权 | 直连日常已登录 Chrome/Edge；`~0.1s` 极速看屏 + 微信/游戏本地 OCR；**晃动鼠标瞬间接管**（停手 2 秒自动恢复） | [查看详情](./computer_use/README.md) |
| **🛡️ 防误关托盘守护 + 置顶任务监控**<br>`close_guard` | 误点 `✕`/`Alt+F4` 杀掉后台任务，或切去干别的活时看不清哪些会话还在跑/刚跑完 | 点关闭自动收进托盘，后台任务 **100% 不断连**；内置**无任务栏、零闪烁置顶轻透明小胶囊**，实时监测**运行中 / 后台 Swarm / 侧边聊天 / 未读完成**（基于生成态 `status=8` 与终态回复步复核零误报；完成绿点高亮 + 2 秒无声轻气泡；**在应用内阅读后约 1.5 秒自动消红**；单击展开/再点折叠，托盘右键一键显隐） | [查看详情](./close_guard/README.md) |
| **🌿 对话分支与跨用户分享**<br>`branch_conversation` | 长对话想从中间某轮分叉探索，或想把对话连同 Swarm 团队发给其他用户无缝续聊 | 现代 Studio 风格可视化工具（搜索、按项目分组、轮次预览、`~0.5s` 免重启开分支）；支持跨系统导出/导入 **`.agyshare`** 分享包（完整迁移 Swarm 成员、子代理与讨论板，自动脱敏本机路径与 API Key）及 Markdown 交接文档 | [查看详情](./branch_conversation/README.md) |
| **💬 精简阶段播报规则（Codex 风格）**<br>`rules` | 复杂任务全程“黑盒沉默”不知道卡在哪，或动辄输出长篇流水账太啰嗦 | 全局写入 `~/.gemini/config/GEMINI.md`（不覆盖已有规则）：**简单任务静音**，复杂任务仅在阶段切换时同轮附带 **1 句 ≤35 字中文进度**（已确认/完成什么 + 下一步做什么），不占额外回合、不刷流水账 | [查看规则](./rules/concise-progress.md) |

> 💬 **想了解底层原理或进阶配置？** 直接问你的 Agent，或点进表格右侧的模块目录查看详情。

---

## 🚀 手动快速上手

如果你习惯自己在终端敲命令安装（需 **Git** 与 **Python 3.10+**，`computer_use` 另需 **Node.js 20+**；不确定装没装也没关系，自检工具会直接提示）：

**1. 克隆仓库**

```bash
git clone https://github.com/hhhzingy/antigravity-toolkit.git
cd antigravity-toolkit
```

**2. 启动交互式安装向导**（输入 `A` 一键安装全部模块，输入编号按需单装，输入 `D` 健康体检）

- **Windows (PowerShell)**：
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\install.ps1
  ```
- **macOS & Linux（含远程 SSH 终端）**：
  ```bash
  bash ./install.sh
  ```

<details>
<summary>💡 习惯命令行参数一键直达？（点击展开）</summary>

- **Windows ([install.ps1](./install.ps1))**：`powershell -ExecutionPolicy Bypass -File .\install.ps1 -All`（按需单装用 `-Module 2`，体检用 `-Doctor`，卸载用 `-Uninstall` 或 `-Uninstall -Module 2`）
- **macOS & Linux ([install.sh](./install.sh))**：`bash ./install.sh --all`（按需单装用 `--module 2`，体检用 `--doctor`，卸载用 `--uninstall` 或 `--uninstall --module 2`）
</details>

**3. 运行健康自检**（检查依赖环境、浏览器直连开关与各模块状态）

```bash
python scripts/doctor.py   # Ubuntu/Linux 若无 python 别名请运行 python3 scripts/doctor.py
```

---

## 📖 日常使用与卸载

所有模块均独立运行在你的个人目录下，随时可单独启用或干净卸载（不懂操作细节？直接让你的 Agent 代劳，或点进模块文档）：

### ⚡ 桌面与浏览器极速控制（`computer_use` · [模块文档](./computer_use/README.md)）
- **首次开启直连（点 2 下）**：在日常 Chrome 地址栏打开 `chrome://inspect/#remote-debugging`（Edge 打开 `edge://inspect/#remote-debugging`）勾选 **Enable remote debugging**，再到 Antigravity 的 **MCP Servers** 点击 **Refresh**。
- **日常体验**：直接让 Agent 查看已打开的网页或点击桌面软件；AI 操作鼠标时**轻轻晃一下鼠标**即可立即接管控制权。
- **一键装卸**：安装运行 `computer_use/setup_other_device.ps1`（Win）或 `computer_use/setup_linux.sh`（Linux）；卸载运行 `powershell -ExecutionPolicy Bypass -File .\computer_use\uninstall_computer_use.ps1`（Win）或 `bash ./computer_use/uninstall_computer_use.sh`（Linux）。

### 🛡️ 防误关托盘守护与置顶任务监控（`close_guard` · [模块文档](./close_guard/README.md)）
- **无感守护**：安装后自动后台运行并设为登录自启；点 `✕` 或按 `Alt+F4`（Linux 含 `Ctrl+Q`）自动隐藏到托盘，后台任务照常运行。
- **内置置顶任务小胶囊**：随守护自动启停、绝不占任务栏、零 Token 消耗；实时监测主会话、Swarm/子代理与**侧边聊天（Side Questions）**状态，内置 `status=8` 生成态与 `step_type=15` 终态回复校验防误报；单击展开/再点折叠（点外部空白不收起），完成后绿点高亮 + 弹 2 秒无声轻气泡，**在 Antigravity 内查看该对话后自动同步已读消红**；右键托盘图标点击 **`任务监控浮窗`** 即可随时开关，右键胶囊可调低/中/高透明度与深浅主题。
- **唤回与退出**：Windows 左键单击托盘图标唤回窗口；右键托盘点 **`彻底退出 Antigravity (Quit)`** 才真正关闭。
- **一键卸载**：Windows 运行 `powershell -ExecutionPolicy Bypass -File .\close_guard\uninstall_close_guard.ps1`；macOS / Linux 运行 `bash ./close_guard/uninstall_close_guard.sh`。

### 🌿 对话分支与跨用户分享（`branch_conversation` · [模块文档](./branch_conversation/README.md)）
- **随手分叉**：右键系统托盘图标点 **`对话分支克隆...`** 打开现代 Studio 可视化窗口（支持搜索对话、查看完整轮次内容并一键跳进新对话）；或直接在聊天框对 Agent 说 *“把当前对话克隆到第 5 轮”*；也可运行 `~/mcp-gui-workspace/antigravity-branch/branch_conversation.py --gui`。
- **跨用户分享与 Swarm 迁移**：在 Studio 窗口右上角点击 **`↗ 导出分享`** / **`↙ 导入分享`**（或直接对 AI 说 *“把当前对话导出为 .agyshare 发给同事”*），一键把主对话及关联的 `/swarm` 团队、子代理和讨论板脱敏打包，发给 Windows / macOS / Linux 上的其他 Antigravity 用户导入续聊。
- **一键卸载**：Windows 运行 `powershell -ExecutionPolicy Bypass -File .\branch_conversation\uninstall_branch_tool.ps1`；macOS / Linux 运行 `bash ./branch_conversation/uninstall_branch_tool.sh`。

### 💬 精简阶段播报全局规则（`rules` · [规则文件](./rules/concise-progress.md)）
- **Codex 风格轻量进度**：简单任务直接给结果不播报；复杂多步骤任务（≥3 步）仅在阶段切换（开始排查 / 定位根因 / 开始修改 / 验证结果 / 遇阻转向）时，与工具调用同一轮附带 1 句 ≤35 字中文进度，杜绝流水账且不增加额外调用轮次。
- **无损一键装卸**：安装运行 `python rules/install_rules.py`（或通过向导选择模块 `4`），幂等追加到 `~/.gemini/config/GEMINI.md`（与 `agy` CLI 配置）且绝不覆盖已有规则；卸载运行 `python rules/install_rules.py --uninstall` 仅精确移除本段落。

---

## ❓ 常见问题排查 (FAQ)

<details>
<summary><b>1. 开启 Chrome / Edge 远程调试怎么操作？会影响平时上网和账号安全吗？</b></summary>

非常安全，只需点两下：
1. 复制 `chrome://inspect/#remote-debugging`（Edge 复制 `edge://inspect/#remote-debugging`），粘贴到浏览器地址栏并回车。
2. 勾选页面中的 **Enable remote debugging** 复选框即可。

该开关仅允许**你本机当前登录账号**下的本地程序连接浏览器，不会向局域网或公网暴露任何端口，账号密码与日常浏览完全不受影响。
</details>

<details>
<summary><b>2. Windows 下点了右上角 <code>✕</code> 把窗口收起来后，右下角没看到图标去哪找？</b></summary>

Windows 默认会把新加入的托盘图标收进折叠区。点击任务栏右下角时间/输入法旁的 **向上小箭头 `^`** 就能看到 Antigravity 图标；按住它直接拖到任务栏外侧，以后就能一眼看见、单击唤起。
</details>

<details>
<summary><b>3. Antigravity 官方自动升级新版本后，我需要重新安装一遍吗？</b></summary>

**完全不需要！** 工具集中的所有模块均以外部协作与标准配置方式工作，绝不改动 Antigravity 自身的安装包文件。无论官方如何静默升级，已安装的增强模块都会持续稳定生效。
</details>

<details>
<summary><b>4. Windows 运行脚本时提示“在此系统上禁止运行脚本”怎么办？</b></summary>

这是 Windows PowerShell 默认的执行策略提示。你可以直接用上方的“懒人模式”让 Agent 帮你处理，或者像手动教程那样加上 `-ExecutionPolicy Bypass` 参数运行（例如 `powershell -ExecutionPolicy Bypass -File .\install.ps1`），无需改动系统全局安全设置。
</details>

<details>
<summary><b>5. Linux 支持哪些桌面环境？Wayland 会话可以使用吗？</b></summary>

目前 Linux 版已在 **Ubuntu / Debian 系列的 X11 (Xorg) 桌面会话**下完成全面测试。若系统默认处于 Wayland 会话，建议在登录界面点击右下角齿轮图标切换为 **Ubuntu on Xorg** 登录，以获得完整的防误关拦截与极速屏幕操控体验。
</details>

<details>
<summary><b>6. 遇到某个功能没生效，不知道哪里缺了配置怎么办？</b></summary>

最省心的办法是直接对 Antigravity 说：*“帮我运行 antigravity-toolkit 的 doctor.py 检查一下哪里没配好并修复”*。你也可以在项目根目录手动运行 `python scripts/doctor.py`（Linux 为 `python3 scripts/doctor.py`），它会逐项扫描依赖工具、浏览器远程调试状态及各模块配置，并给出一步步修复指引。
</details>

---

## 🤝 欢迎一起让它变得更好！

这是一个面向所有 Antigravity 用户的开放式增强工具集，后续还会持续加入更多实用模块。无论你是：
- 在使用中遇到了问题，想把 `doctor.py` 的诊断结果贴到 Issue 里反馈；
- 日常使用 Antigravity 时冒出了“要是能这样就好了”的新模块点子；
- 还是想让自己的 Agent 帮忙改改代码、完善文档或跨平台兼容并发起 Pull Request；

我们都非常欢迎你的加入！第一次参与开源也没关系，可以先阅读 **[参与贡献指南 (CONTRIBUTING.md)](./CONTRIBUTING.md)**；英文说明请见 **[English README (README_EN.md)](./README_EN.md)**。

如果这个工具集帮你省下了重复扫码登录的时间，或者救回了差点被误关的 AI 任务，欢迎在右上角点亮一颗 **Star ⭐** 支持一下！

---

## 🙏 致谢与开源项目声明

本工具集中的 `computer_use`（桌面与浏览器极速控制）模块在构建过程中集成、打补丁优化并借鉴了以下优秀的开源项目（本仓库仅包含原创工具、部署脚本与增量 `.patch` 补丁，上游仓库在安装时按需拉取，相关版权与许可归各原项目所有）：

- **[CursorTouch/Windows-MCP](https://github.com/CursorTouch/Windows-MCP)**（MIT）：作为 Windows 原生桌面与视觉控制引擎基础，本仓库通过 `windows-mcp-speedup.patch` 对其进行了纯视觉极速模式与单焦点窗口扫描改造；同时本仓库自研的 Linux 引擎 `linux-gui-mcp` 也参考并对齐了其工具接口与“晃动鼠标瞬间接管”安全设计。
- **[AB498/computer-control-mcp](https://github.com/AB498/computer-control-mcp)**（MIT）：作为跨平台本地 OCR 与防黑屏截图引擎基础，本仓库通过 `computer-control-mcp-opti.patch` 为其补充了高分屏 DPI 感知、单窗口坐标偏移还原与多屏边界裁剪优化。
- **[ChromeDevTools/chrome-devtools-mcp](https://github.com/ChromeDevTools/chrome-devtools-mcp)**（Apache-2.0）：作为浏览器直连控制引擎，本仓库封装了跨平台自动连接启动方案与路由规则，实现直接复用日常已登录的 Chrome / Edge 会话。
- 同时感谢 [RapidOCR](https://github.com/RapidAI/RapidOCR)、[windows-capture](https://github.com/NiiightmareXD/windows-capture)、[python-mss](https://github.com/BoboTiG/python-mss)、[MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) 与 [Astral uv](https://github.com/astral-sh/uv) 等底层开源生态组件。

---

## 📄 开源协议

本项目原创内容基于 [MIT License](./LICENSE) 开源，你可以自由地使用、修改和分享。
