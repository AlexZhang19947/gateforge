<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.svg" />
    <img src="docs/assets/banner-light.svg" alt="GateForge — 与智能体实现解耦的协作协调核心与可插拔原生 CLI" width="100%" />
  </picture>
</p>

<p align="center">
  <a href="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml"><img src="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/release-v3.0.0-0969DA?style=flat" alt="Release v3.0.0" />
  <img src="https://img.shields.io/badge/python-%3E%3D3.10-3776AB?style=flat&logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/runtime%20deps-0-10B981?style=flat" alt="零运行时依赖" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-08C?style=flat" alt="License: MIT" /></a>
</p>

<p align="center">
  <strong>轻量级、与智能体实现解耦的协作协调核心 × 可插拔原生 CLI。</strong><br/>
  让各家智能体用自己的原生 CLI 与登录态自主工作，让 GateForge 负责任务修订、交接、只读 Git/补丁核验、顺序独审、受控派发与人工验收。纯 Python ≥3.10 标准库，零运行时依赖，零业务仓污染。
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="docs/ARCHITECTURE.md">架构说明</a> ·
  <a href="docs/LOCAL.md">本地交接指南</a> ·
  <a href="skills/gateforge/SKILL.md">Agent Skill</a> ·
  <a href="CHANGELOG.md">更新日志</a> ·
  <a href="https://github.com/AlexZhang19947/gateforge-intake">GateForge Intake</a>
</p>

---

## v3.0.0 核心变化

GateForge **v3.0.0** 将协作协调核心与具体模型运行时彻底解耦，并正式退役了重复的旧 v2 编排栈（完整历史代码永久存档于 Git tag [`v2-legacy-archive`](https://github.com/AlexZhang19947/gateforge/tree/v2-legacy-archive)）：

- **无模型被动协调核心（M2）**：不安装任何模型 CLI、不登录、不联网即可跑完 `plan → register → receive → assess → rework → revoke` 完整闭环。
- **可插拔原生智能体层（M3）**：纯标准库 `gateforge.agents`（`protocol` / `registry` / `dispatch`）+ 独立适配器 `codex`、`opencode`、直连 `agy`。新增第四个智能体**零改动**协调核心、数据库结构、其他适配器与 CLI 枚举。
- **已验证安全护栏（F1–F4）**：修复未决检查点读取与混合历史库保护、原子人工交回、GitHub 工单认领逐项核验与分页 linkback、清理归属核对与真实执行回执校验。
- **OpenCode 2.6.7 实测回读**：自动通过 `session.message.list` 回读 `actual_model` 与 `actual_variant`（适配 2.6.7 边界游标与省略 `sessionID` 格式），在 `retry`/`error` 流上保持 fail-closed `unknown` 同时保留安全可观测性。
- **真正大幅瘦身**：生产代码从 **19,844 行（v2.0.0）** 降至 **13,565 行（70 个文件）**，三版 Python GitHub Actions CI 从 **~2m14s** 降至 **~20–26s**。

---

## 架构总览

```mermaid
flowchart LR
    OP["操作者 / 主会话<br/>(目标、范围、批准)"] --> CORE["GateForge 核心 (M2)<br/>plan / register / receive / assess / rework / revoke"]
    CORE --> OBS["只读观察器<br/>Git 提交、补丁、范围与残留"]
    CORE --> DG["DispatchGuard (M3)<br/>显式 permit_id、单写者租约、epoch 栅栏"]
    DG --> CODEX["codex<br/>(支持强制只读沙箱)"]
    DG --> OC["opencode<br/>(opencode / opencode-go + 会话回读)"]
    DG --> AGY["agy<br/>(直连 CLI，不依赖 Orca)"]
    DG --> EXT["第 4+ 个智能体<br/>(运行时注册或 entry_points)"]
    CODEX & OC & AGY & EXT --> CORE
    CORE --> END["显式人工验收"]
```

分层边界、退役模块与保留的历史安全保护详见 **[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)**。

---

## 快速上手

### 安装

```bash
pip install git+https://github.com/AlexZhang19947/gateforge.git@v3.0.0
gateforge --version   # gateforge 3.0.0
```

### 1. 本地被动协调（无需任何模型 CLI）

v3 本地协调请使用独立、干净的私有 `--state-root`（不要与旧 v2 `state.db` 混用）。

```bash
gateforge --state-root /path/to/private-v3 plan --contract task.json --workspace /path/to/repo
gateforge --state-root /path/to/private-v3 register --contract task.json --workspace /path/to/repo --approve <CONTRACT_DIGEST>
gateforge --state-root /path/to/private-v3 receive <task_id> --input receipt.json --artifact patch.diff --workspace /path/to/repo
gateforge --state-root /path/to/private-v3 assess <task_id>
```

报告、补丁、自主提交、顺序独审与返工的完整示例见 **[`docs/LOCAL.md`](docs/LOCAL.md)**。

### 2. 可插拔原生智能体检查

```bash
gateforge agents list
gateforge agents check --agent codex
gateforge agents check --agent opencode
gateforge agents check --agent agy
```

| 智能体 | 角色 | 强制只读 | 说明 |
| :--- | :--- | :---: | :--- |
| `codex` | `implement`, `review`, `plan` | 是 | 使用 `codex exec --ephemeral --json -s read-only\|workspace-write`；`resume` 需显式传 `session_id`。 |
| `opencode` | `implement`, `plan` | 否 | 支持 `opencode` 与 `opencode-go`（`--model <provider/model>#<effort>`，Go 默认带 `--title GateForge`）；通过 `session.message.list` 回读真实 `actual_model` / `actual_variant`。 |
| `agy` | `plan`, `implement` | 否 | 直连 `agy --print --output-format json`（不依赖 Orca）；`--mode plan` 为建议式规划而非操作系统级只读沙箱。 |
| 自定义扩展 | 任意 | 自行声明 | 通过 `AgentRegistry.register(...)` 或 `gateforge.agents` entry point 接入。 |

### 3. 只读预检与风险评估

```bash
gateforge doctor --project my-app
gateforge shadow-eval --project my-app --repo main --base HEAD~1 --head HEAD
```

---

## CLI 命令速查

| 命令 | 用途与说明 |
| :--- | :--- |
| `gateforge plan` / `register` / `receive` / `assess` / `rework` / `revoke` | 本地被动协调生命周期（`receive`、`assess`、`rework`、`revoke` 使用位置参数 `<task_id>`；零模型调用、零隐式联网）。 |
| `gateforge agents list` / `agents check --agent <name>` | 查看已注册智能体及真实能力声明（无硬编码枚举）。 |
| `gateforge init --project <id>` | 在外置 `~/.config/gateforge/` 初始化配置，不污染业务仓库。 |
| `gateforge doctor [--project <id>]` | 静态检查 Python、本机 CLI、`models.json` 与项目 profile。 |
| `gateforge shadow-eval --project <id> --repo <k> [--base <ref>] [--head HEAD]` | 纯只读 Git diff 审计（高危路径、测试防篡改告警、密钥扫描）。 |
| `gateforge status [--project <id>] [--reconcile]` | 查看本地任务或旧版 `state.db` 记录（`--reconcile` 纯只读）。 |
| `gateforge invocation inspect\|resolve` / `usage <run_id>` | 旧版调用记录只读查看与脱敏用量核对。 |
| `gateforge abort` / `supersede` / `quota` | 旧版运行中止/替换与模型池冷却提示。 |

> 已退役的旧 v2 编排命令（`run`、`resume`、`discuss`、`drive`、`promote`、`verify`、`open-pr`）完整存档于远端 tag [`v2-legacy-archive`](https://github.com/AlexZhang19947/gateforge/tree/v2-legacy-archive)。

---

## 安全边界

- **显式授权**：`DispatchGuard` 强制要求 `authorized=True` 与唯一 `permit_id`；按真实路径（解析符号链接）限制单工作区最多 1 个活跃写者；校验 `owner_epoch` 栅栏；拒绝取消后的迟到回写；超时/异常保持 `UNKNOWN`。
- **Fail-Closed 身份与来源**：`opencode` 绝不用 `declared_model` 冒充 `actual_model`，内部 `retry`/`error` 流保持 `unknown` 并仅保留安全诊断信息。
- **零隐式副作用**：被动协调流程不代提交 Git、不跑 `--apply`、不代跑项目测试、不写入外部平台。
- **零依赖、零侵入**：纯 Python ≥3.10 标准库，所有状态与配置均置于业务仓库之外。
- **F3 / F4 防护**：`ops/issue_sync.py` 逐项核验工单认领结果并分页查询 linkback；`ops/closeout.py` 强制核对归属与执行回执后才报 `cleaned`。

---

## 验证

- GitHub Actions 覆盖 Python **3.10 / 3.11 / 3.12**，**187 项测试**（单轮约 **20–26 秒**全绿）。
- 涵盖 M2 被动协调、M3 可插拔智能体（含 AST 零供应商依赖检查、第 4 智能体热插拔、6 线程并发防重、symlink 冲突与 OpenCode 2.6.7 回读解析）、F1–F4 回归、历史 `UNKNOWN` 只读保护与仓库卫生检查。

## 共建与致谢

- **[@qdb0704](https://github.com/qdb0704)** — 多模型对抗验证机制共创与核心设计贡献者。
- **[@Anne2046168](https://github.com/Anne2046168)** — 首位社区用户、早期实战测试与真实使用反馈贡献者。

## 开源协议

[MIT](LICENSE)
