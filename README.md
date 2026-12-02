# t3-orchestrator-kit

**Zero-Fork（零源码魔改）的官方 T3 Code 多 Agent 统筹与远程审批套件**。

专为以下工作流设计：
- **内网运行官方 T3 Code**：保留官方单端口 Web UI（`:3773`）、Git Worktree 隔离、Turn Diff/Checkpoint 与多模型委派，**不 Fork 源码，随时官方无痛升级**。
- **统筹代决策，大事才找人**：统筹线程遵循 Tier 0/1/2 分级裁决矩阵，吸收 80%~90% 日常确认并沉淀到项目 `.orchestrator/decisions.md`；仅高风险、真歧义或熔断时通过 MCP 发起 `esc-xxxx` 升级卡片。
- **非内网远程操作闭环**：
  - **手机 SSH 极简控制（`t3ctl`）**：专为窄屏终端优化，秒查舰队状态、树形层级、待拍板卡片、去噪消息流与一键回复放行；
  - **远程浏览器同域双开（`T3 Code` + `/inbox`）**：反代把 `/` 指向 T3 Code、`/inbox` 指向本套件轻量审批页；忙时在 `/inbox` 10 秒点选拍板，闲时切回 T3 Code 看完整子线程流与 Diff。

---

## 目录结构

```text
t3-orchestrator-kit/
├── bin/
│   ├── t3ctl                     # 手机 SSH & 桌面统一 CLI
│   └── t3-gate-mcp               # 零依赖 stdio MCP Server（给统筹线程调用）
├── t3_orch/
│   ├── config.py                 # 配置与项目注册 (~/.t3-orchestrator/config.json)
│   ├── t3_adapter.py             # 唯一防腐层：封装官方 `t3 --json` 契约 + `doctor` 自检
│   ├── store.py                  # SQLite (WAL + flock) + 项目 .orchestrator/decisions.md 同步
│   ├── beads_adapter.py          # 可选 Beads (`bd`) 任务依赖图适配（未安装时优雅降级）
│   ├── gate_mcp.py               # 6 个统筹裁决与升级 MCP 工具
│   ├── cli.py                    # `t3ctl` 子命令实现
│   └── inbox_server.py           # 同域 `/inbox` HTTP 审批服务与 JSON API
├── web/index.html                # 自包含暗色响应式 `/inbox` 前端（无构建步骤）
├── templates/                    # POLICY.md / WORKFLOW.md / ORCHESTRATOR_SKILL.md / decisions.md
├── deploy/                       # Caddyfile / nginx.conf / macOS launchd 模板
└── tests/                        # 标准库 unittest 全量测试
```

**零第三方 Python/Node 运行时依赖**：仅需 Python 3.10+（已在 3.12 验证）及已安装的官方 `t3` CLI。

---

## 快速开始（5 分钟跑通）

### 1. 链接 `t3ctl` 到 PATH
```bash
ln -sf /path/to/t3-orchestrator-kit/bin/t3ctl ~/.local/bin/t3ctl
```

### 2. 初始化目标项目并注册
```bash
t3ctl init-project /path/to/your-project --name myproj
```
这会在项目下写入 `.orchestrator/{POLICY.md,WORKFLOW.md,decisions.md}`，并注册到 `~/.t3-orchestrator/config.json`。

### 3. 给你的 T3 Agent 运行时挂上 `t3-gate-mcp`
将 `/path/to/t3-orchestrator-kit/bin/t3-gate-mcp` 注册为 stdio MCP Server（例如 Claude Code / Codex / ZCode 的 MCP 配置中）：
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
MCP 暴露 6 个工具：`orch_get_policy`、`orch_record_decision`、`orch_escalate_to_human`、`orch_check_escalation`、`orch_list_escalations`、`orch_ledger_ready`。

### 4. 运行环境自检
```bash
t3ctl doctor
```

### 5. 启动官方 T3 Code + `/inbox` 审批后台
```bash
# 1) 官方 T3 Code 后台常驻（或使用 t3 up / t3 service install）
t3 serve --port 3773

# 2) 启动轻量 /inbox 服务（仅监听 127.0.0.1:3774）
t3ctl inbox
# 若需额外 Token 保护：
T3_ORCH_TOKEN="your-secret" t3ctl inbox
```
macOS 可直接参考 [deploy/launchd/com.t3orch.inbox.plist](deploy/launchd/com.t3orch.inbox.plist) 配置开机自启。

---

## 手机 SSH 常用速查（`t3ctl`）

```bash
t3ctl ls                          # 紧凑列表：[RUN]/[WAIT]/(!) 前6位ID 标题 耗时
t3ctl ls --waiting                # 只看需要关注或阻塞中的线程
t3ctl tree                        # 树形查看 统筹 -> 子Agent 委派关系
t3ctl pending                     # 待我拍板：Tier-2 升级卡片 + 原生 pendingRequestCount 兜底
t3ctl reply esc-0001 A --note "按推荐方案继续"   # 10秒拍板并自动唤醒原统筹线程继续推进
t3ctl show 1b8dca                 # 查看最近消息（自动折叠超 6 行代码块，加 --raw 看全文）
t3ctl watch 1b8dca                # 增量盯屏状态变化与新消息（Ctrl+C 退出）
t3ctl decisions                   # 查看已沉淀的 Tier-1 / Tier-2 决策账本
t3ctl run "重构鉴权模块并补齐测试"   # 发起带统筹引导与历史决策的新统筹线程
t3ctl doctor                      # 升级 T3 Code 后 5 秒契约冒烟自检
```

---

## 远程网页同域反代（端口映射场景）

切勿把 `:3773` 或 `:3774` 无鉴权裸映射到公网。推荐使用 **Caddy / Nginx / Tailscale** 挂载在同一域名下并开启强鉴权与 WebSocket 转发：
- `/` → `127.0.0.1:3773`（官方 T3 Code Web UI + WS）
- `/inbox*` → `127.0.0.1:3774`（轻量待拍板工作台）

配置模板见 [deploy/Caddyfile.example](deploy/Caddyfile.example) 与 [deploy/nginx.conf.example](deploy/nginx.conf.example)。如果开启了独立域或定制前缀，可在 `~/.t3-orchestrator/config.json` 中设置 `"t3_web_base_url": "https://t3.example.com"`，`/inbox` 里的跳转链接会自动适配。

---

## 可选进阶：接入 Beads (`bd`) 跨会话任务图账本

当项目任务存在复杂依赖或超长周期需要频繁重开统筹线程时，可安装 [Beads](https://github.com/steveyegge/beads)：
```bash
brew install beads
t3ctl ledger init --project myproj
t3ctl ledger ready --project myproj
```
未安装 `bd` 时，`t3ctl ledger` 与 `orch_ledger_ready` 会返回友好的提示信息并优雅降级，不影响其余全部功能。

---

## 官方 T3 Code 升级安全流程

得益于 Zero-Fork + 单一防腐层（[t3_orch/t3_adapter.py](t3_orch/t3_adapter.py)），升级流程只需两步：
1. 按官方方式升级 `t3`（如 `t3 update`）；
2. 执行 `t3ctl doctor` 校验 `t3 status` 与 `t3 thread list/show` 契约是否完全兼容。若上游微调字段，仅需更新 `t3_adapter.py` 一个文件。

---

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```
