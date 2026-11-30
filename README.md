# codex-worker

Antigravity MCP App 插件、独立 CLI Skill 与混合编排工作流（基于开源 [Silhouette-my/codex-in-anti](https://github.com/Silhouette-my/codex-in-anti) MIT 协议构建并增强）。

## 特性概览

- **白名单配置隔离（`isolated` 模式）**：通过 `--ignore-user-config` 跳过 `~/.codex/config.toml` 中的桌面插件、MCP、Hooks 与 Memories，仅白名单提取 `model`、`model_provider`、`model_reasoning_effort`、provider 配置及 `features.shell_snapshot` 等必要项。
- **MCP App 实时过程面板（`codex_worker`）**：
  - `start_codex_task` 动态读取 `~/.codex/config.toml`（以及可选的 `worker.config.toml` 覆盖）中的 `model` 与 `model_reasoning_effort`（忽略调用方传入的降档或旧模型参数），默认开启 `persist = true`（方便跨轮复用 `session_id` 与 Prompt 缓存），`timeout = 1200s`。
  - 提供 `wait_codex_task` 与 `open_codex_panel`，支持对话内联卡片和侧边栏运行监控。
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

## 环境自检

```bash
python3 ~/.gemini/config/plugins/codex-in-anti/server/codex_run.py doctor
```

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
