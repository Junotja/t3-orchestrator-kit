# t3-orchestrator-kit

**Zero-Fork（零源码魔改）的官方 T3 Code 多 Agent 统筹与远程审批套件**（支持 macOS / Linux / 原生 Windows）。

专为以下工作流设计：
- **内网运行官方 T3 Code**：保留官方单端口 Web UI（默认 `:3773`）、Git Worktree 隔离、Turn Diff/Checkpoint 与多模型委派，**不 Fork 源码，随时官方无痛升级**。
- **统筹代决策 + 双通道 Gate（MCP + CLI）**：统筹线程遵循 Tier 0/1/2 分级裁决矩阵，吸收 80%~90% 日常确认并沉淀到项目 `.orchestrator/decisions.md`；优先通过 `t3-gate-mcp` 调用，若运行时未挂载 MCP 也可无缝回落到 `t3ctl gate` 命令写入同一份账本与审批卡片。
- **任务池 + 网页直接管理项目 + 精准跳转**：
  - `/inbox` 提供「**待我拍板**」「**任务池 (Tasks)**」「**运行舰队**」「**决策账本**」四合一工作台，可在网页里直接注册新项目目录、配置 T3 Web 地址、把任务先放任务池或立即派给统筹；
  - 自动从线程链接提取 `environmentId` 与 `threadId`，精准生成本地 T3 Web 路由 **`/<environmentId>/<threadId>`** 与桌面端唤起链接 **`t3code://threads/<environmentId>/<threadId>`**。
- **手机窄屏 SSH CLI（`t3ctl`）**：专为窄屏终端优化，秒查舰队状态、树形层级、任务队列、待拍板卡片、去噪消息流与一键回复放行。

---

## 目录结构

```text
t3-orchestrator-kit/
├── pyproject.toml                # 零依赖安装配置（pip install -e . 生成 t3ctl / t3-gate-mcp）
├── bin/
│   ├── t3ctl / t3ctl.cmd         # macOS/Linux/Windows CLI 入口
│   └── t3-gate-mcp / .cmd        # stdio MCP Server 入口
├── t3_orch/
│   ├── config.py                 # 配置、项目注册与跨平台路径处理 (~/.t3-orchestrator/config.json)
│   ├── t3_adapter.py             # 唯一防腐层：封装官方 `t3 --json` 契约、链接解析与 `doctor` 自检
│   ├── store.py                  # 跨平台文件锁 (fcntl/msvcrt) + SQLite (tasks/escalations/decisions/interactions)
│   ├── beads_adapter.py          # 可选 Beads (`bd`) 任务依赖图适配（未安装时优雅降级）
│   ├── gate_mcp.py               # 8 个统筹裁决、交互审计与升级 MCP 工具
│   ├── cli.py                    # `t3ctl`（含 `task` / `gate` / `trust` / `audit` / `model`）
│   └── inbox_server.py           # 同域 `/inbox` HTTP 审批与交互审计 API 服务
├── web/index.html                # 自包含暗色响应式 `/inbox` 前端（无构建步骤）
├── templates/                    # POLICY.md / WORKFLOW.md / ORCHESTRATOR_SKILL.md / decisions.md
├── deploy/                       # Caddyfile / nginx.conf / macOS launchd / Windows Task Scheduler
└── tests/                        # 标准库 unittest 全量测试
```

**零第三方 Python/Node 运行时依赖**：仅需 Python 3.10+ 及已安装的官方 `t3` CLI。

---

## 快速开始（macOS / Linux / Windows）

### 1. 安装入口命令
- **通用推荐（全平台，尤其 Windows 原生环境强烈推荐）**：
  ```bash
  pip install --no-build-isolation --no-deps -e /path/to/t3-orchestrator-kit
  ```
  安装后即可在任意终端直接运行 `t3ctl` 和 `t3-gate-mcp`（Windows 会自动生成 `.exe`）。
- **macOS / Linux 免安装软链**：
  ```bash
  ln -sf /path/to/t3-orchestrator-kit/bin/t3ctl ~/.local/bin/t3ctl
  ```
- **Windows 不安装直接使用**：将 `C:\path\to\t3-orchestrator-kit\bin` 加入系统 `PATH`（内置 `t3ctl.cmd` 与 `t3-gate-mcp.cmd`）。

### 2. 初始化目标项目并注册（也可直接在 `/inbox` 网页的「⚙ 设置」或「+ 新建任务」里添加）
```bash
t3ctl init-project /path/to/your-project --name myproj
```
会在项目下写入 `.orchestrator/{POLICY.md,WORKFLOW.md,decisions.md}`，并注册到 `~/.t3-orchestrator/config.json`。

### 3. 给你的 T3 Agent 运行时挂上 `t3-gate-mcp`（可选，已有 `t3ctl gate` CLI 兜底）
将 `t3-gate-mcp`（或 `/path/to/t3-orchestrator-kit/bin/t3-gate-mcp`）注册为 stdio MCP Server：
```json
{
  "mcpServers": {
    "t3-gate": {
      "command": "/path/to/t3-orchestrator-kit/bin/t3-gate-mcp",
      "args": []
    }
  }
}
```
> 若某个 Provider 尚未挂载 MCP，只要 `t3ctl` 在 PATH 中，统筹主线程会自动回退调用 `t3ctl gate policy / decision / escalate`。

### 4. 运行环境自检并启动服务
```bash
# 自检 t3 契约与本地账本
t3ctl doctor

# 1) 启动官方 T3 Code 服务（默认 3773）
t3 serve --port 3773

# 2) 启动轻量 /inbox 审批服务（默认 127.0.0.1:3774）
t3ctl inbox
# 带 Token 保护或自定义 T3 地址：
T3_ORCH_TOKEN="your-secret" t3ctl inbox --t3-url http://127.0.0.1:3773
```
启动后浏览器打开 **`http://127.0.0.1:3774/inbox`**：
- 页面右上角「**打开 T3 Code**」与每条线程下的「**在 T3 Web 打开**」会自动识别同主机 `:3773` 或同域反代（也可点「**⚙ 设置**」随时修改为你的外网映射地址）。
- macOS 常驻参考 [deploy/launchd/com.t3orch.inbox.plist](deploy/launchd/com.t3orch.inbox.plist)；Windows 定时自启参考 [deploy/windows/register-inbox-task.ps1](deploy/windows/register-inbox-task.ps1)。

---

## 常用 CLI 速查（`t3ctl`）

```bash
# 舰队 & 手机 SSH 监控
t3ctl ls --all                    # 紧凑列表：[RUN]/[WAIT]/(!) 前6位ID 标题 耗时
t3ctl tree --all                  # 树形查看 统筹 -> 子Agent 委派关系
t3ctl show 1b8dca                 # 查看最近消息（自动折叠超 6 行代码块，加 --raw 看全文）
t3ctl watch 1b8dca                # 增量盯屏状态变化与新消息（Ctrl+C 退出）

# 任务池 & 统筹启动（支持可追踪目标契约 R1/X1/C1 与信任模式）
t3ctl task add "重构鉴权并补测试" --project myproj --priority P0 \
  --trust strict --req "保持旧 Token 兼容" --redline "禁止放宽已有测试断言" --case "空 Token 返回 401"
t3ctl task ls
t3ctl task dispatch task-0001     # 派发并自动绑定 thread_id
t3ctl run "修复导出接口超时" --project myproj   # 一步创建任务并派给统筹
t3ctl audit task-0001             # 查看条款追踪、人话交互战报与父子线程消息

# 拍板与账本
t3ctl pending                     # 待我拍板：Tier-2 升级卡片 + 原生 pendingRequestCount 兜底
t3ctl reply esc-0001 A --note "按推荐方案继续"   # 拍板并自动唤醒原统筹线程
t3ctl decisions                   # 查看已沉淀的 Tier-1 / Tier-2 决策账本
t3ctl trust show                  # 查看当前全局信任模式 (strict/balanced/autonomous)
t3ctl trust set balanced          # 切换全局默认信任模式
t3ctl doctor                      # 升级 T3 Code 后 5 秒契约冒烟自检

# 双通道 Gate & Audit CLI（给未挂载 MCP 的 Agent 调用）
t3ctl gate policy --project myproj
t3ctl gate log --project myproj --task task-0001 --kind delegate --worker worker-api --clause R1 --summary "派单实现 Token 兼容层"
t3ctl gate decision --project myproj --topic "缓存策略" --choice "沿用本地内存" --rationale "单机部署无需 Redis"
t3ctl gate escalate --project myproj --title "是否删除旧表" --summary "确认无历史查询依赖后删除" --option "A:先重命名归档" --option "B:直接删除" --recommended A

# 模型分层（统筹专用强模型 + 执行防误继承）
t3ctl model show --project myproj
t3ctl model set-orchestrator --provider antigravity --model gemini-pro-orchestrator-neon --option thought_level=high
t3ctl model set-worker --mode explicit --provider antigravity --model gemini-4-carbon --option thought_level=medium
# 或者让执行子 Agent 显式读取 T3 项目默认模型（防继承统筹高思考选项）：
t3ctl model set-worker --mode project_default
```

---

## 模型分层策略（统筹专用模型 + 执行默认/轻量模型）

在 T3 Code 中，`delegate_task` 若省略 `target` 会默认继承父统筹线程的模型与高思考选项。本套件通过 **双槽位 + 三级优先级（单任务 > 项目 `.orchestrator/models.json` > 全局 `config.json`）** 解决误继承：
1. **统筹主线程（硬控制）**：启动统筹任务时自动按解析出的 `orchestrator_model` 传入 `t3 thread start --provider ... --model ... --option ...`（普通 `--plain` 任务不受影响）。
2. **执行子 Agent（防继承契约）**：支持三种 `worker_model.mode`（可在 `/inbox` 右上角「**⚙ 设置**」或 `t3ctl model set-worker` 配置）：
   - `project_default`（默认）：指令统筹先读 `t3_project_read` 获取项目 `defaultModelSelection` 并显式传入 `delegate_task.target`；
   - `explicit`（最稳）：向统筹注入精确的 `delegate_task.target` JSON（无选项时显式传 `"options": {}` 清空继承的思考深度）；
   - `inherit`：子 Agent 直接继承统筹模型。

---

## 信任门禁与「交互审计」闭环（v0.4）

针对初次使用多 Agent 时“**看不懂底层琐碎对话、又不敢盲信统筹总结**”的问题，平台内置了三项自动化机制（无需每次手动重写复杂提示词）：
1. **三档信任模式（`trust_mode`，默认 `strict`）**：可在「⚙ 设置」、`t3ctl trust set` 或单任务覆盖配置：
   - **`strict`（新手高保真）**：派发改代码的 Worker 前，强制通过 `/inbox` 弹出 `[Plan Approval]` 拆解确认卡；完工前强制新派**独立只读 Reviewer Worker** 对照条款查 Diff 与测试；末尾输出需求追踪表与假设清单；
   - **`balanced`（平衡模式）**：不阻塞动工，但仍强制记录交互战报并做独立 Reviewer 复核；
   - **`autonomous`（巡航模式）**：仅在 Tier-2 硬门禁时打扰，保留轻量交互战报。
2. **可追踪目标契约（`R1 / X1 / C1`）**：在「+ 新建任务」或 `t3ctl task add --req / --redline / --case` 填写几行要求、红线与用例，系统自动编号并在整个派单与审查链路强制挂钩追踪。
3. **`/inbox` 一屏交互审计**：点击任意任务或统筹根线程的「**交互审计**」（或终端执行 `t3ctl audit <id>`），同时查看：
   - **目标条款追踪**：每条 `R1/X1/C1` 的认领 Worker、状态（`待开始 / 推进中 / 需关注 / 已验证`）与核验结果；
   - **人话交互战报时间线**：聚合 `orch_log_interaction` / `t3ctl gate log` 记录的拆解计划、派单、打回返工、独立 Reviewer 审查、验收放行、自主假设与人类拍板；
   - **父子线程原始对话**：同屏拉取统筹父线程与全部子 Worker 线程的实时消息作为兜底交叉验证。

---

## 远程网页同域反代（端口映射场景）

切勿把 `:3773` 或 `:3774` 无鉴权裸映射到公网。推荐使用 **Caddy / Nginx / Tailscale** 挂载在同一域名下并开启强鉴权与 WebSocket 转发：
- `/` → `127.0.0.1:3773`（官方 T3 Code Web UI + WS）
- `/inbox*` → `127.0.0.1:3774`（轻量待拍板与任务工作台）

配置模板见 [deploy/Caddyfile.example](deploy/Caddyfile.example) 与 [deploy/nginx.conf.example](deploy/nginx.conf.example)。如果是各自独立的端口映射（如直接映射 `3773` 和 `3774`），只需打开 `/inbox` 右上角 **「⚙ 设置」** 填入 T3 Code 的映射地址即可。

---

## 可选进阶：接入 Beads (`bd`) 跨会话任务图账本

```bash
brew install beads
t3ctl ledger init --project myproj
t3ctl ledger ready --project myproj
```
未安装 `bd` 时，`t3ctl ledger` 与 `orch_ledger_ready` 会优雅降级，不影响其余全部功能。

---

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```
