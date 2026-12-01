# codex-worker

Antigravity MCP App 插件、独立 CLI Skill 与混合编排工作流（基于开源 [Silhouette-my/codex-in-anti](https://github.com/Silhouette-my/codex-in-anti) MIT 协议构建并增强）。

## 特性概览

- **白名单配置隔离（`isolated` 模式）**：通过 `--ignore-user-config` 跳过 `~/.codex/config.toml` 中的桌面插件、MCP、Hooks 与 Memories，仅白名单提取 `model`、`model_provider`、`model_reasoning_effort`、provider 配置及 `features.shell_snapshot` 等必要项。
- **MCP App 实时过程面板（`codex_worker`）**：
  - `start_codex_task` 动态读取 `~/.codex/config.toml`（以及可选的 `worker.config.toml` 覆盖）中的 `model` 与 `model_reasoning_effort`（忽略调用方传入的降档或旧模型参数），默认开启 `persist = true`（方便跨轮 `session_id` 续跑与 `fork_from_session_id` / `codex_run.py fork` 并行分叉复用 Prompt 缓存），`timeout = 1200s`（按最后一条指令/事件开始执行的无活动超时重置计时）。
  - 提供 `wait_codex_task`、`open_codex_panel`、`get_codex_usage` 与 `check_codex_update`，支持对话内联卡片、侧边栏多 Tab 监控、按周期/模型/日汇总的 Token 与缓存命中率统计（面板内置可折叠「用量」抽屉，CLI 对应 `codex_run.py stats`），以及 GitHub 更新检查与面板一键「立即更新」（CLI 对应 `codex_run.py check-update` / `update`）。
- **混合编排 Skill（`codex-orchestrator`）**：
  - **主模型（Planner / Reviewer）**：调研、拆解任务、显式分派及最终 Diff Review。
  - **Codex Worker（`/codex-worker-mcp`）**：在 `workspace-write` / `read-only` 沙盒内承担编码、重构、单测与只读分析。
  - **默认执行器（Antigravity Native）**：执行需要联网、特权、VM/容器或工作区外路径访问的宿主机任务与验收测试。
- **环境路径自适应安装**：`install.py` 会自动绑定当前 Python 3.11+ 解释器，并探测非系统路径的 `codex`（如 nvm），写入插件 `mcp_config.json` 的 `env` 中。

## 快速安装

```bash
python3 install.py
# 或
./install.sh
```

常用参数：
- `--force`：覆盖已存在的 `~/.codex/worker.config.toml`
- `--plugin-only` / `--skill-only`：仅安装 MCP 插件或仅安装独立 CLI Skill
- `--skills-dir` / `--plugins-dir` / `--codex-home`：自定义目标安装目录
- `--skip-doctor`：跳过末尾 `codex_run.py doctor` 自检
- `--skip-reload`：跳过安装后自动通知 Antigravity 热重载 MCP Server

## 环境自检

```bash
python3 ~/.gemini/config/plugins/codex-in-anti/server/codex_run.py doctor
```

## 使用指导

### 1. 在 Antigravity 中使用（推荐）

> 首次安装或更新插件后，请在 Antigravity Plugins Manager 中重载 `Codex Worker` 插件或重启 Antigravity，以使最新 MCP 工具与参数生效。

- **自适应混合编排（`/codex-orchestrator`）**：
  直接向主模型描述需求即可，例如：
  ```text
  /codex-orchestrator 实现模块 A 和模块 B，并在宿主机上跑通端到端测试
  ```
  主模型会自动完成调研拆解，并根据任务边界自主选择执行拓扑：
  - **单任务 / 强依赖步骤**：串行执行并复用同一 `session_id`（`resume`）延续上下文。
  - **多个共享底座的独立模块**：自动先执行 1 轮只读预热（`mode: "write"`, `persist: true`）获取 `base_session_id`，再批量并发 `start_codex_task(..., fork_from_session_id=base_session_id)` 扇出执行，最后统一 `wait_codex_task` 收割结果并做 Diff Review。
  - **完全无关的独立模块**：直接并行冷启动多个 Codex Worker。
  - **宿主机边界路由**：需要联网安装依赖、提权、操作 Docker/VM 或跨工作区路径的步骤，自动交由 Antigravity 默认执行器在宿主机执行。

- **直接委派给 Codex（`/codex-worker-mcp`）**：
  适合单模块编码、重构或手动控制调度节奏：
  - 每次 `start_codex_task` 会立即返回 `run_id` 并挂载内联实时时间线卡片，随后调用 `wait_codex_task(run_id=...)` 获取结构化结果；
  - **同一模块多轮迭代**：传入上一次返回的 `session_id` 原地续跑；
  - **多路并发扇出**：先跑预热轮拿到 `base_session_id`，再为并行任务分别传入 `fork_from_session_id=base_session_id`。

- **实时进度与监控面板**：
  让助手打开 Codex Worker 面板（触发 `open_codex_panel`），即可在侧边栏通过多 Tab 实时查看所有运行中/历史任务（含外部 CLI 启动的任务，带 `CLI` 徽章）的命令输出、文件变更与 Token / 缓存命中统计：
  - 点击顶部 **「用量」** 可查看全部/今日/7天/30天及按模型汇总的 Token 消耗。抽屉内的历史用量热力图覆盖 13 个自然周，点击日期可查看当天的运行次数、Token 用量和缓存命中率（也可直接询问助手调用 `get_codex_usage`）；
  - 点击顶部 **「更新 / 有更新」** 可对比 GitHub 最新提交并点击 **「立即更新」** 一键更新重装与热重载：若本地存在可写且干净的 Git 源码仓库则执行 `git pull --ff-only`，若用户通过压缩包/复制目录安装或已删除源码目录，则自动从 GitHub 下载最新归档包覆盖安装（也可在对话中调用 `check_codex_update`）；
  - 支持随时点击 **「停止」** 中止运行中的任务及子进程组。

### 2. 在终端直接使用 CLI（`codex_run.py`）

CLI 模式默认开启面板同步，运行状态会自动出现在 Antigravity 的 Codex Worker 侧边栏面板中（加 `--no-panel-sync` 可关闭）：

```bash
SCRIPT=~/.gemini/config/skills/codex-worker/scripts/codex_run.py

# 1) 单次执行（默认 isolated + workspace-write + --ephemeral）
python3 "$SCRIPT" exec -C /path/to/repo \
  --prompt "Implement module X and run unit tests."

# 2) 持久化会话 + 续跑（保留 Prompt 缓存）
python3 "$SCRIPT" exec -C /path/to/repo --persist \
  --prompt "Inspect core architecture and shared types only. Do not edit files."
python3 "$SCRIPT" resume -C /path/to/repo "<SESSION_ID>" \
  --prompt "Implement module X based on our previous analysis."

# 3) 基于预热会话并行分叉（fork）
python3 "$SCRIPT" fork -C /path/to/repo "<BASE_SESSION_ID>" \
  --prompt "Implement module A in src/mod_a/ and run tests." &
python3 "$SCRIPT" fork -C /path/to/repo "<BASE_SESSION_ID>" \
  --prompt "Implement module B in src/mod_b/ and run tests." &
wait

# 4) Git worktree 分支隔离（适合会修改共同文件或需要独立分支评审的并行任务）
python3 "$SCRIPT" exec -C /path/to/repo --worktree feat-a \
  --prompt "Implement feature A."
python3 "$SCRIPT" fork -C /path/to/repo --worktree feat-b "<BASE_SESSION_ID>" \
  --prompt "Implement feature B."

# 5) 查看历史/今日/按模型的 Token 使用量与缓存命中率
python3 "$SCRIPT" stats --period all --table
python3 "$SCRIPT" stats --period today --table

# 6) 检查 GitHub 更新并一键拉取重装
python3 "$SCRIPT" check-update --force --table
python3 "$SCRIPT" update
```

### 3. 缓存复用与并行隔离最佳实践

- **预热轮保持 `mode: "write"`**：在 Prompt 中约束“只读调研、不修改文件”，使后续写代码 `resume` / `fork` 时的系统前缀与沙盒配置完全一致，避免前缀缓存失效。
- **按文件边界选择是否启用 `worktree`**：多个并行模块修改**严格互不重叠的目录**且不会争抢同一构建产物时，共享同一 `cwd` 可获得最高前缀缓存命中率；若可能修改相同文件、公共配置/锁文件或共享构建目录，请各自指定不同的 `worktree` 名称。
- **分叉分支的后续修补用自身 `session_id`**：每个 `fork` 任务都会生成独立的新 `session_id`；若某分支在验收时报错需要继续修改，直接传该分支返回的 `session_id` 续跑，不要再次传 `fork_from_session_id`。

## 目录结构

```text
codex-worker/
├── install.py
├── install.sh
├── LICENSE
├── README.md
├── plugin/
│   └── codex-in-anti/
│       ├── plugin.json
│       ├── mcp_config.json
│       ├── assets/
│       │   ├── app.html
│       │   └── logo.svg
│       ├── server/
│       │   ├── codex_run.py
│       │   ├── handoff_schema.json
│       │   └── mcp_server.py
│       └── skills/
│           ├── codex-orchestrator/SKILL.md
│           └── codex-worker-mcp/SKILL.md
├── profiles/
│   └── worker.config.toml
└── skill/
    └── codex-worker/
        ├── SKILL.md
        ├── resources/handoff_schema.json
        └── scripts/codex_run.py
```
