# agy-codex-worker

[LaymanBrian/agy-codex-worker](https://github.com/LaymanBrian/agy-codex-worker) 提供 Antigravity MCP App 插件、独立 CLI Skill 与混合编排工作流（基于开源 [Silhouette-my/codex-in-anti](https://github.com/Silhouette-my/codex-in-anti) MIT 协议构建并增强）。

## 特性概览

- **白名单配置隔离（`isolated` 模式）**：Python 3.10+ 默认使用 `--ignore-user-config`，只转发白名单内的模型、provider、`model_instructions_file` 和工作器设置。提示词文件的相对路径以 `$CODEX_HOME` 为基准，`worker.config.toml` 可覆盖主配置。仅转发已启用的 GPT with Taste 插件及它已审核的 Hooks，支持本地和 Git marketplace。可在工作器配置中按插件 ID 设 `enabled = false` 来停用这些 Hooks。
- **MCP App 实时过程面板（`agy-codex-worker_codex_worker`）**：
  - `start_codex_task` 动态读取 `~/.codex/config.toml`（以及可选的 `worker.config.toml` 覆盖）中的 `model` 与 `model_reasoning_effort`（忽略调用方传入的降档或旧模型参数），默认开启 `persist = true`（方便跨轮 `session_id` 续跑与 `fork_from_session_id` / `codex_run.py fork` 并行分叉复用 Prompt 缓存），`timeout = 1200s`（按最后一条指令/事件开始执行的无活动超时重置计时）。
  - 每个任务都由主模型在主对话中首次等待，保持内联任务卡片展开；首次超时后按预计剩余时间选择直接等待或委派等待。
  - 提供 `wait_codex_task`、`open_codex_panel`、`get_codex_usage` 与 `check_codex_update`，支持对话内联卡片、侧边栏 Runs 监控和独立 Usage 页面。Usage 按周期、项目、模型和日期汇总 Token 与缓存命中率（CLI 对应 `codex_run.py stats`）。在 Runs 页面可检查 GitHub 更新并点击「立即更新」（CLI 对应 `codex_run.py check-update` / `update`）。
- **混合编排 Skill（`codex-orchestrator`，Codex-First 均衡委派）& 插件内置默认规则（`rules/AGENTS.md`）**：
  - 插件启用时自动通过 `rules/AGENTS.md` 在新对话生效，**无需每次手动输入 `/codex-orchestrator`**（临时跳过可在对话中直接说明，长期停用在 Plugins Manager 关闭插件即可）。
  - **主模型（轻规划 / 评审 / 微调）**：负责轻量定位（1–3 次查询）、架构拆解、直接调用 `wait_codex_task`、Diff Review，以及真正的小规模精准微调（≤1–2 文件、≤~30 行），避免揽下主体编码。
  - **agy-codex-worker（`/codex-worker-mcp`）**：默认承接**主体工程实现**（新功能、重构、≥3 文件或 >~30 行改动、单测编写、离线构建测试、并行任务及深度只读排查）。
  - **默认执行器（派发与宿主机操作）**：负责派发 `start_codex_task`、`git diff` 核验、少量收尾胶水改动，以及必须依赖宿主机环境的联网安装、提权、Docker/VM/硬件与 `git commit`/`push`。
- **环境路径自适应安装**：`install.py` 会自动绑定当前 Python 3.10+ 解释器，并探测非系统路径的 `codex`（如 nvm），写入插件 `mcp_config.json` 的 `env` 中。内置 TOML 解析器支持无额外依赖的 Python 3.10 环境。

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
- `--skip-reload`：跳过安装后的 MCP 热重载。同名插件有活跃任务或无法确认任务状态时，安装器和面板更新会照常复制文件，推迟重载。
- `--force-reload`：跳过活跃任务检查，可能中断任务。与覆盖配置的 `--force` 无关；同时传入 `--skip-reload` 时仍跳过重载。
- `--data-dir`：覆盖安装器用于重载安全检查的运行数据目录。默认读取已安装 MCP 服务的 `--data-dir`，否则使用 `CODEX_WORKER_DATA_DIR` 或默认插件数据目录。

### 从 `codex-in-anti` 升级

运行同一安装命令。先等旧插件、新插件及关联 CLI 的任务结束；如果任一已知目录有活跃任务或状态未确认，迁移会停止，任务结束后重新运行即可。安装器会将默认数据合并到 `~/.gemini/antigravity/plugin_data/agy-codex-worker`，保留旧目录作为备份，并将旧插件移出插件目录。独立 CLI Skill 仍安装到 `skills/codex-worker`；如果 MCP 使用外部自定义数据目录，请将 CLI 的 `CODEX_WORKER_DATA_DIR` 指向同一目录。若 Antigravity 尚未发现新服务，请在 Plugins Manager 中重载 `agy-codex-worker`。

使用 `--skip-reload` 升级时（包括旧面板发起的更新），安装器会停用 `codex-in-anti` 并安装 `agy-codex-worker`，但不会自动刷新。旧面板若提示无法刷新 `codex-in-anti_codex_worker`，这是因为旧服务已退役；若新服务尚未显示，请在 Plugins Manager 中重载 `agy-codex-worker`。

## 环境自检

```bash
python3 ~/.gemini/config/plugins/agy-codex-worker/server/codex_run.py doctor
```

Windows 上可用 `py -3 install.py` 安装。若 Antigravity 中能读但不能写，确认任务使用 `mode: "write"`，
`cwd` 使用 `C:\repo` 或 `\\server\share\repo` 这样的 Windows 绝对路径。需要写入其他目录时，
传入 `add_dir`（独立 CLI 使用 `--add-dir`）。从与 Antigravity 相同的 Windows 用户和环境运行
`codex doctor`，检查该 `CODEX_HOME` 下的 `[windows]` 沙箱配置及 `.sandbox/sandbox.log`（如果存在）。
如使用自定义 Codex 目录，安装时用 `--codex-home` 将同一目录写入 MCP 启动配置。

## 使用指导

### 1. 在 Antigravity 中使用（推荐）

> 首次安装或更新插件后，请在 Antigravity Plugins Manager 中重载 `agy-codex-worker` 插件或重启 Antigravity，以使最新 MCP 工具与参数生效。

- **自适应混合编排（`/codex-orchestrator`）**：
  直接向主模型描述需求即可，例如：
  ```text
  /codex-orchestrator 实现模块 A 和模块 B，并在宿主机上跑通端到端测试
  ```
  主模型会自动完成调研拆解，并根据任务边界自主选择缓存最优的执行拓扑：
  - **独立 / 弱耦合的并行任务（如常规前后端分离开发）**：直接并发冷启动各自独立的 agy-codex-worker（不传 `session_id` 也不传 `fork_from_session_id`），各自只加载自己需要的文件并保持内部高缓存命中；服务端也会主动拦截对同一活跃 `session_id` 的并发 `resume`。
  - **共享厚重公共底座的多路并行任务（如大型单仓共享 Schema/协议/核心类型）**：先执行 1 轮只读预热（`mode: "write"`, `persist: true`，仅加载公共底座，不读各端实现）获取 `base_session_id`，再批量并发 `start_codex_task(..., fork_from_session_id=base_session_id)` 扇出执行，最后统一 `wait_codex_task` 收割结果并做 Diff Review。
  - **同一模块的连续迭代/修补**：串行复用该模块自己返回的 `session_id`（`resume`）延续上下文。
  - **宿主机边界路由**：需要联网安装依赖、提权、操作 Docker/VM 或跨工作区路径的步骤，自动交由 Antigravity 默认执行器在宿主机执行。

- **直接委派给 Codex（`/codex-worker-mcp`）**：
  适合单模块编码、重构或手动控制调度节奏：
  - 每次 `start_codex_task` 会立即返回 `run_id` 并挂载内联实时时间线卡片，随后调用 `wait_codex_task(run_id=...)` 获取结构化结果；
  - **同一模块多轮迭代**：传入上一次返回的 `session_id` 原地续跑；
  - **多路并发扇出**：先跑预热轮拿到 `base_session_id`，再为并行任务分别传入 `fork_from_session_id=base_session_id`。

- **实时进度与监控面板**：
  让助手打开 agy-codex-worker 面板（触发 `open_codex_panel`），即可在侧边栏通过多 Tab 实时查看所有运行中/历史任务（含外部 CLI 启动的任务，带 `CLI` 徽章）的命令输出、文件变更与 Token / 缓存命中统计：
  - **项目与 Antigravity 对话绑定**：每个任务都会自动记录所属项目（`project_name` / `project_path`）与调用它的 Antigravity 对话标题及 ID（通过显式 `conversation_id`、CLI 环境变量 `ANTIGRAVITY_CONVERSATION_ID` 以及 `ConversationService` 自动解析）；Tab 标签与任务头部直接展示项目和对话徽章，并支持在顶部下拉框或点击徽章一键按「项目 / 对话」筛选任务；
  - 切换到 **Usage**，选择「全部 / 今日 / 7天 / 30天」。通过项目选择器或「按项目汇总」表选择项目，总计、13 周历史热力图和模型明细会一同切换。也可让助手调用 `get_codex_usage`，例如传入 `{"period":"7d","project":"/path/to/repo"}`。同名项目以完整路径区分；没有项目记录的历史任务归入 **Unknown project**；
  - 点击顶部 **「更新 / 有更新」** 可对比 GitHub 最新提交并点击 **「立即更新」** 一键更新重装与热重载：若本地存在可写且干净的 Git 源码仓库则执行 `git pull --ff-only`，若用户通过压缩包/复制目录安装或已删除源码目录，则自动从 GitHub 下载最新归档包覆盖安装（也可在对话中调用 `check_codex_update`）；
  - 支持随时点击 **「停止」** 中止运行中的任务及子进程组。

### 2. 在终端直接使用 CLI（`codex_run.py`）

CLI 模式默认开启面板同步，运行状态会自动出现在 Antigravity 的 agy-codex-worker 侧边栏面板中（加 `--no-panel-sync` 可关闭）：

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

# 5) 查看全部项目，或筛选指定项目最近 7 天的用量
python3 "$SCRIPT" stats --period all --table
python3 "$SCRIPT" stats --period 7d --project "/path/to/repo" --table

# 6) 检查 GitHub 更新并一键拉取重装
python3 "$SCRIPT" check-update --force --table
python3 "$SCRIPT" update
```

### 3. 缓存复用与并行隔离最佳实践

- **绝不对不同任务共用同一 `session_id` 做 `resume`**：例如前端与后端是两条独立任务线，共享同一 `session_id` 会导致并发写冲突（服务端会直接拒绝）或串行上下文污染与过早压缩。
- **按共享前缀比例选冷启动或 `fork`**：常规前后端分离直接各自冷启动独立会话最省 Token；仅当多个并行任务都必须阅读大量相同协议/Schema/公共规范时，才先跑 1 轮只读预热（`mode: "write"`、仅读公共文件），再用 `fork_from_session_id` 分叉。
- **按文件边界选择是否启用 `worktree`**：多个并行模块修改**严格互不重叠的目录**且不会争抢同一构建产物时，共享同一 `cwd` 可获得最高前缀缓存命中率；若可能修改相同文件、公共配置/锁文件或共享构建目录，请各自指定不同的 `worktree` 名称（续跑 worktree 任务时直接将该 worktree 路径作为 `cwd` 传入，不要再次传 `worktree`）。
- **分叉分支的后续修补用自身 `session_id`**：每个 `fork` 任务都会生成独立的新 `session_id`；若某分支在验收时报错需要继续修改，直接传该分支返回的 `session_id` 续跑，不要再次传 `fork_from_session_id`。
- **长任务分段等待**：首次由主模型在主对话中直接调用 `wait_codex_task({ run_id })`，省略 `timeout`（默认等 150 秒，终态提前返回）。保持内联卡片展开，不搭配 `update_focus`。
  - **仍在运行**：用 `elapsed_sec`、`idle_sec`、`delta_events`、`command_elapsed_sec`、`active_command_hint` 和文件变化估算剩余时间。预计剩余 ≤ 300 秒且已运行 < 300 秒时，继续直接等待，每次默认 150 秒。
  - **预计剩余 > 300 秒或已运行 ≥ 300 秒**：通过 `run_command` 后台运行 CLI（支持时设置 `WaitMsBeforeAsync=500`，并让 `NotificationTimeoutSeconds` 大于 CLI 预算）。后台轮询期间不需要模型轮次。例如 Linux/macOS 用 `python3 "$HOME/.gemini/config/plugins/agy-codex-worker/server/codex_run.py" wait --run-id 20261205-103000-a1b2c3 --timeout 900`；将示例 ID 换成本次运行的 ID；Windows PowerShell 用 `py -3` 替换 `python3`。自定义安装时引用实际脚本路径；独立技能安装的脚本在 `codex-worker/scripts/` 下。MCP 使用不同的数据目录时传入 `--data-dir "<数据目录>"`。
  - **无法使用 shell（例如 Plan Mode）**：复用 `flash_lite` 的只读 `codex-waiter`，单次分配等待预算上限为 600–900 秒，累计约 10–15 次等待后重建。
  - **终态通知**：CLI 返回 `0` 表示已到终态（包括失败或取消）。CLI 或 waiter 通知终态后，主模型直接调用一次 `wait_codex_task({ run_id })` 读取原始交接和可用的差异摘要。CLI 返回 `124` 则重新估算等待预算；返回 `2` 则检查参数、运行 ID 和数据目录。
- **并行等待**：一次传入至多 20 个 ID：`wait_codex_task({ run_ids: [...], wait_mode: "any" })`。处理已完成的交接，下次只等待 `running_run_ids`；需等所有任务进入终态时用 `"all"`。批量响应不含差异摘要，需要时调用单任务等待。
- **等待配置**：单次预算限制在 `default_timeout_sec` 与 `max_timeout_sec` 之间，两者默认都是 150 秒，以避开 Antigravity 实测的 180 秒调用硬超时。默认传 55 秒或 300 秒都按 150 秒等待。其他宿主可用 `CODEX_WAIT_MAX_TIMEOUT` 提高上限（范围 `150–900` 秒）；例如设为 900 后，传 300 秒就按 300 秒等待。`CODEX_WAIT_DEFAULT_TIMEOUT` 可提高下限（范围 `150–max_timeout_sec` 秒）；环境变量不能把预算降到 150 秒以下。响应中的 `requested_timeout_sec` 与 `effective_timeout_sec` 分别列出请求值（省略或传 `null` 时为 `null`）和实际预算。
- **MCP 等待进度**：客户端提供 `params._meta.progressToken` 时，服务器每隔 15 秒发送 MCP 进度通知。使用 Antigravity 时仍应保留 150 秒上限；进度通知不能作为绕过 180 秒调用期限的依据。
- **用量快照**：`CODEX_USAGE_SNAPSHOT_INTERVAL_SEC` 默认 `1800` 秒，设为 `0` 关闭定时快照。CLI 的 `stats --snapshot` 增量刷新，`stats --rebuild-snapshot` 从源文件重建，`stats --repair` 修复后自动重建。MCP 和 CLI 使用相同的数据目录时共享快照。

## 目录结构

```text
agy-codex-worker/
├── install.py
├── install.sh
├── LICENSE
├── README.md
├── plugin/
│   └── agy-codex-worker/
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
