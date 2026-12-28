<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.svg" />
    <img src="docs/assets/banner-light.svg" alt="GateForge — 三层多模型对抗验证 × 崩溃可恢复的确定性交付控制面" width="100%" />
  </picture>
</p>

<p align="center">
  <a href="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml"><img src="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/python-%3E%3D3.10-3776AB?style=flat&logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/macOS%20%7C%20Linux%20%7C%20Windows-4493F8?style=flat" alt="全平台支持" />
  <img src="https://img.shields.io/badge/runtime%20deps-0-10B981?style=flat" alt="零运行时依赖" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-08C?style=flat" alt="License: MIT" /></a>
</p>

<p align="center">
  <strong>三层多模型对抗验证 × 崩溃可恢复的确定性交付控制面。</strong><br/>
  别让单一 AI 自己审自己、也别让多 Agent 群聊在互相附和中失控漂移。GateForge 在隔离 Worktree 中统一编排 Codex / OpenCode / Antigravity / DSH / Pi，用<strong>三层结构化对抗与 SQLite WAL 崩溃恢复</strong>守住每一笔代码合入；可纯终端无界面运行，也可与 <a href="https://github.com/stablyai/orca"><strong>Orca</strong></a> 原生配合作为可视化驾驶舱。
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="docs/SETUP.zh-CN.md">配置指南</a> ·
  <a href="skills/gateforge/SKILL.md">Agent Skill</a> ·
  <a href="https://github.com/AlexZhang19947/gateforge-intake">GateForge Intake</a> ·
  <a href="#三层多模型对抗验证">三层对抗机制</a> ·
  <a href="#失败路径验收矩阵-a01-a29">A01-A29 验收矩阵</a>
</p>

---

> **当前开发版** · 真实 Go 操作需要独立宿主证明。跨平台隔离通过验收前，所有平台均禁用真实 Crossproof 执行。下文保留接口说明和已发布版本用法，详见[配置与当前限制](docs/SETUP.zh-CN.md)。

[本地交接指南](docs/LOCAL.md)介绍如何接收报告、补丁和自主提交，按顺序完成独审与返工。此流程不启动智能体。[GateForge 3.0 架构说明](docs/ARCHITECTURE.md)列出了可插拔 `agents/` 层、已退役/外置模块与 M5 验收清单。

> 开发版支持 `init --original-route` 保留 Orca 协调、Go 编码、Codex 独审。请先看 `doctor --project` 的六种组合和预览中的 `delivery_readiness`。模板不授予执行权限。讨论草稿须经明确确认，单个合同可用 `run --contract` 传入。

## 为什么选择 GateForge？

- **真正的多模型对抗，而非 AI 互相附和**：单模型自审容易放过自己的 Bug，多 Agent 群聊则常常陷入客套式“一致通过”。GateForge 通过**三层结构化对抗**，确保没有模型能靠话术糊弄过关。
- **把你已有的多模型订阅拧成一股绳**：一份外置 `models.json` 统一混排 Codex、OpenCode、Antigravity（Gemini / Claude）、DSH、Pi 与 Claude Code —— 高额度模型写常规代码，一旦命中高危路径自动升为 `heavy` 重装轨由前沿模型严审，并用 fail-closed `verify_actual_model` 拦截上游静默换模型。
- **崩溃不翻车、Rebase 不误合、生产必人工**：SQLite 外部 WAL 在 `resume` 时回读远端对账（绝不双 PR / 双合入）；Rebase 经 `candidate_id` 自动作废旧审批；AI 原地打转自动触发人工仲裁；生产上线硬锁 `mandatory_human`。
- **零依赖、零侵入业务仓库**：纯 Python ≥3.10 标准库，支持 macOS / Linux / Windows；所有状态、脱敏 CAS 与隔离 Worktree 全部外置在仓库之外。

### 纯 Prompt / 群聊多 Agent vs. GateForge

| 常见故障模式 | 纯 Prompt / 群聊多 Agent | GateForge 确定性控制面 |
| :--- | :--- | :--- |
| 自审放水 / 群聊互相附和 | 模型顺着前面话术点头，或自行驳回缺陷 | **三层多模型对抗**：草案审批、剥离话术 `VERIFY`、容器反例一票否决 |
| 建 PR / 合入中途崩溃 | 重复开 PR 或盲目重试 | **外部副作用 WAL** + 幂等键 + `resume` 远端回读对账 |
| 多控制器并发 / 人工手改 | 竞态覆写、状态错乱 | **SQLite `owner_epoch` CAS 栅栏**、`takeover`/`handback` 与全序短租约锁 |
| Rebase 后旧审批失效 | 误用过期绿灯直接合入 | **统一 `candidate_id`** 自动作废过期审查与审批 |
| 上游静默降级换弱模型 | 毫无察觉 | **Fail-Closed `verify_actual_model`**、冻结路由快照与高危路径自动升轨 |
| 削弱测试 / 泄露密钥 / 死循环 | 大 diff 中极易漏检 | **`PreHandoffHook`**、`TamperGuard`、强制 `Redactor`、CI 分诊与震荡熔断 |

---

## 三层多模型对抗验证

1. **方案草稿**。命令行 `discuss` 保存用户约束，参与者讨论由独立的 Python 接口提供。只有经用户批准的草稿才能用 `promote --approve-draft` 生成合同。
2. **第二层 — 剥离话术的纯证据裁判（`gateforge verify`）**：独立审查器**只看** `base..head` diff 与验收标准，绝不接收执行器自述草稿；所有缺陷锚定至 `HEAD`（无证据阻塞项升人工裁决、绝不静默丢弃），执行器无权自行驳回阻塞项。
3. **第三层 — 加固容器反例一票否决沙箱**：不可信 PoC 运行在 `--network=none --read-only --cap-drop=ALL --user 65534:65534` 无凭据容器中，**仅当**无超时证明 `base PASS → head FAIL` 时才获得一票否决权。

---

## 完整端到端闭环架构

```mermaid
flowchart LR
    IN["Issue / 需求想法<br/>(可选 GateForge Intake)"] --> S0["Stage 0：方案草稿<br/>与拆单 (RFC -> Contract)"]
    S0 --> EXEC["隔离 Worktree 编码<br/>Coder 槽位 + PreHandoffHook"]
    EXEC --> VER["纯证据独立裁判 VERIFY<br/>Auditor + 容器反例沙箱"]
    VER -->|"打回返工 / 反例否决"| EXEC
    VER -->|"裁决通过"| PR["WAL 幂等开 PR &<br/>串行合入 (CI 门禁)"]
    PR --> DONE["Staging 产物核验 /<br/>生产人工门禁 -> Done"]
```

**内置开箱适配器**：Codex CLI · OpenCode CLI · Orca + Antigravity（Gemini / Claude）。  
**开放可插拔（`models.json` / Orca Host）**：DSH · Pi · Claude Code · Gemini CLI · Cursor。

---

## 快速上手

### 方式 A：智能体驱动（推荐）
将 [`skills/gateforge/SKILL.md`](skills/gateforge/SKILL.md) 装入你的智能体，先用 **[`docs/SETUP.zh-CN.md`](docs/SETUP.zh-CN.md)** 顶部的填空模板一键配好，之后直接用自然语言推进真实任务：
- **接手真实 GitHub Issue**：*“用 GateForge 接 Issue #42：先 `--dry-run` 给我看轨道和模型分配，我确认后再 `--execute` 到独立 `verify` 通过。”*
- **模糊想法先起草（Stage 0）**：*“先用 `gateforge discuss` 跨模型起草「给导出接口加异步队列」的方案，定稿后再 `promote` 成交付单。”*
- **随时人工介入**：*“暂停当前 run 让我手改几行（`takeover`）”* → *“我改完了，`handback` 交还给 GateForge 继续跑。”*

### 方式 B：终端 CLI（macOS / Linux / Windows）
```bash
# 安装 v2.0.0（含 Batch 1–4 安全底座加固、连续驱动 `drive`、Crossproof 适配器与外置 Profile 分层策略）
pip install git+https://github.com/AlexZhang19947/gateforge.git@v2.0.0
# 或跟踪最新 main：
# pip install git+https://github.com/AlexZhang19947/gateforge.git@main

gateforge init --project my-app       # 自动探测本机智能体并打印 Next Steps
gateforge doctor --project my-app     # 检查 Python、CLI、models.json 与 profile
gateforge run --project my-app --goal "修复边界校验" --dry-run
gateforge shadow-eval --project my-app --repo main --base HEAD~1 --head HEAD
```

> **外置 Profile 分层默认 Crossproof 策略（v2.0.0）**：在 `~/.config/gateforge/profiles/<project>.json` 中可选配置 `crossproof` 块（`enabled_tiers: ["M", "L"]`、`enabled_risks: ["high"]`、`discuss_verifier`、`verify_verifier`、`bin`、`auto_trace_dir: true`），实现 S 级常规单保持轻量（`none`）、M/L 或 `high` 风险任务在 `discuss --project <p>` / `verify` / `drive` 自动启用 Crossproof 与 `.trace/<run_id>/` 自动绑定；开发版禁止用 CLI 降低强制验证要求，详见[配置说明](docs/SETUP.zh-CN.md)。

开发版的返工批准、检查证据、历史恢复和真实执行边界见[交付验收约定](docs/DELIVERY.md)。
### CLI 核心命令速查（对齐 `cli.py`）

| 命令 | 用途与安全边界 |
| :--- | :--- |
| `gateforge init --project <id>` / `doctor [--project <id>]` | 自动探测本机智能体，在外置 `~/.config/gateforge/` 生成配置（业务仓零污染），并自检 Python / CLI / 配置合法性。 |
| `gateforge discuss --topic "<q>" [--project <id>] [--tier S\|M\|L] [--risk normal\|high] [--write-rfc] [--verifier {none,auto,crossproof}] [--must ...] [--forbid ...] [--anchor ...] [--must-change ...]` | 建立待批准的草稿。显式参数不能取消强制验证。真实外部验证仍受隔离门禁限制。 |
| `gateforge promote <rfc_id> [--approve-draft] --project <id> --repo <repo>` | 将拍板的 RFC 项转为 `task_contract.v1` JSON。 |
| `gateforge run --project <id> --goal "<g>" [--repo <k>] [--gh-issue <N>] [--tier S\|M\|L] [--risk normal\|high] [--timeout <sec>] (--dry-run \| --execute)` | 零副作用预演（`--dry-run`）或在隔离 worktree 启动真实交付（`--execute`），支持 WAL 保护的 Issue 认领与幂等 linkback。 |
| `gateforge drive <run_id> [--until {scout,route_pre_review,implement,verify,pr,merge,staging,done}] [--ci-exit-code <N>] [--verifier {none,auto,crossproof}] [--max-steps <N>] [--dry-run]` | 连续驱动已有 run 推进本地与外部阶段（默认 `--until verify`）。命令行最远支持 `--until pr`，合并及部署由具备相应权限的 Python 控制器负责。**`--until done` 仅推进至 `GATE_DONE` 并强制停在 `WAITING_HUMAN` / `PENDING_DONE`**，绝不自动置 `human_confirmed=True` 或直接进入 `CLOSED`。通过 SQLite 独占 lease（`drive:<run_id>`）防并发双驱动；等 CI/人工审批绝不持有 merge 锁；入锁前重新核验远端 live `head_sha`、`base_branch`、approver、Required CI 与锁 TTL。 |
| `gateforge verify <run_id> --ci-exit-code <N> [--ci-log-file <path>] [--verifier {none,auto,crossproof}] [--crossproof-trace-dir <dir>] [--crossproof-xray-target <path>] [--dry-run]` | 独立纯证据 `VERIFY` 裁判（实时校验必须显式传 `--ci-exit-code`，不做乐观默认）。可选接 Crossproof `verify --offline` / `xray` 事后取证（`crossproof` 模式下 fail-closed）。 |
| `gateforge open-pr <run_id> [--dry-run \| --execute] [--base-branch <br>] [--title ...] [--body ...] [--human-prod-approved] [--human-hotfix-approved]` | 默认 `--dry-run`（零远端写入、零 WAL 变更）；`--execute` 经外部 WAL 幂等创建 PR，并强制执行分支与生产门禁校验。 |
| `gateforge status [--project <id>] [--reconcile]` | 查看 `state.db` 中的运行记录。`--reconcile` 执行**纯只读孤儿对账**（检查 PID、worktree 与 WAL 状态，绝不修改 `state.db` 或删除 worktree）。 |
| `gateforge resume <run_id>` / `abort <run_id>` / `supersede <run_id> --by <id>` | 崩溃后回读远端对账待决 WAL 记录，或中止/替换活跃 run 并释放锁与声明。 |
| `gateforge shadow-eval --project <id> --repo <k> [--base <ref>] [--head HEAD]` | 纯只读 git diff 审计（高危路径、测试防篡改、密钥脱敏与 CI 分诊）。 |
| `gateforge quota reset <pool>` / `quota hint <pool>=<pct>` | 管理模型池冷却状态与额度水位提示。 |

> **下一步 →** 智能体配置填空模板、4 套订阅抄作业配方与 Windows 说明见 **[`docs/SETUP.zh-CN.md`](docs/SETUP.zh-CN.md)**。

---

## 安全底座与失败路径验收矩阵 A01-A29

全部核心不变量均在 `tests/` 中离线故障注入验证（Python 3.10 / 3.11 / 3.12 **144 项测试全绿**，含 [`tests/test_acceptance_matrix.py`](tests/test_acceptance_matrix.py)）：
- **原子控制面与外部 WAL（A01, A02, A17）**：裁决与租约单事务提交、`owner_epoch + expected_phase` CAS 栅栏，外部副作用 WAL 严格幂等（`DISPATCHED` / `UNKNOWN` / `MANUAL_REQUIRED` 绝不盲目重发）。
- **全序短租约锁与并发隔离（A03–A05, A26, A28）**：单 run 独占驱动 lease（`drive:<run_id>`）、等待 CI/人工审批不持 merge 锁，以及 `status --reconcile` 纯只读孤儿对账。
- **候选、CI 与部署完整性（A06–A09, A20, A25）**：CI 证据严格按 `candidate_id` 绑定、合入锁内重新校验远端实时 `head_sha` / approver / CI，生产门禁硬锁 `mandatory_human`。
- **对抗护栏与 Fail-Closed 校验（A10–A15, A19, A21, A22, A27, A29）**：本地自检剥离外部凭据、落盘前强制 `Redactor` 脱敏、fail-closed `verify_actual_model` 与 Crossproof 契约严校验。

## 路线图与生态

- **v1.8 – v1.9（已完成）**：零依赖 SQLite WAL 底座、双引擎适配器、`shadow-eval`、`run --execute` / `verify` / `open-pr`、Stage 0 `discuss` / `promote` 与容器隔离反例沙箱。
- **v2.0.0（已发布）**：安全底座加固（原子 verdict/lease、轨道超时、`status --reconcile`、WAL/FSM/门禁校验）、连续驱动 `gateforge drive --until ...`（至 `GATE_DONE` 强制停等人工确认）、零侵入可选 Crossproof 双阶段适配器（`discuss` / `verify` / `drive`）以及外置 Profile 分层默认 Crossproof 策略（`enabled_tiers` / `enabled_risks` / `auto_trace_dir`）。
- **独立生态外挂（已发布）**：[**GateForge Intake**](https://github.com/AlexZhang19947/gateforge-intake) —— 全自动只读 GitHub Issue 侦察 + 维护者 `gateforge:approved` 标签授权触发交付。
- **v2.1（下一阶段）**：单文件离线取证仪表盘与基于真实样本的能效复盘。

## 透明承诺与能力边界

- **无黑盒分配**：`gateforge init` 会明确说明探测到的工具、每个角色的模型与强度分配理由，以及诚实的对抗多样性评级（`cross_family` vs `same_family`）。
- **零遥测、零侵入**：仅 `allowed_providers` 白名单内的供应商接触项目上下文；落盘日志强制脱敏；业务仓库 0 新增个人文件。
- **明确红线**：绝不托管/上传 API Key、绝不绕过分支保护、绝不自动部署生产（硬锁 `mandatory_human`）、绝不在无加固无网容器时自动执行不可信反例代码。

## 模型用量

用 `gateforge usage RUN_ID` 只读核对交付调用。报告脱敏显示各次用量、耗时与费用来源。
[用量核对说明](docs/SETUP.zh-CN.md#单次任务用量核对)介绍如何提供标准价及独立凭据。

## 共建与致谢

- **[@qdb0704](https://github.com/qdb0704)** — 多模型对抗验证机制共创与核心设计贡献者。
- **[@Anne2046168](https://github.com/Anne2046168)** — 首位社区用户、早期实战测试与真实使用反馈贡献者。

## 开源协议
[MIT](LICENSE)
