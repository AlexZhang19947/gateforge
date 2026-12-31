<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.svg" />
    <img src="docs/assets/banner-light.svg" alt="GateForge — 与智能体实现解耦的协作协调核心与可插拔原生 CLI" width="100%" />
  </picture>
</p>

<p align="center">
  <a href="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml"><img src="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://github.com/AlexZhang19947/gateforge/releases/latest"><img src="https://img.shields.io/github/v/release/AlexZhang19947/gateforge?style=flat&color=0969DA" alt="最新发行版" /></a>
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
  <a href="docs/SETUP.zh-CN.md">配置指南</a> ·
  <a href="docs/LOCAL.md">本地交接指南</a> ·
  <a href="docs/DELIVERY.md">交付与安全边界</a> ·
  <a href="skills/gateforge/SKILL.md">Agent Skill</a> ·
  <a href="CHANGELOG.md">更新日志</a> ·
  <a href="https://github.com/AlexZhang19947/gateforge-intake">GateForge Intake</a>
</p>

---

## 为什么选择 GateForge

多智能体协作很容易把任务状态、供应商登录态、Git 写入与自报测试混在一处。GateForge 将「协作协调」与「具体执行」分离：

- **协调不依赖任何模型运行时**：无需安装模型 CLI 或联网，即可完成任务登记、交付物接收、只读 Git/补丁核验、独立审查意见登记与返工义务追踪。
- **可插拔原生智能体 CLI**：内置 `codex`、`opencode`、`agy` 独立适配器，也支持通过运行时注册或 Python entry point 接入自定义智能体，无需改动协调核心、数据库结构或 CLI 枚举。
- **以证据为准**：每项检查、复现日志、审查问题与返工决定都绑定到精确的内容摘要和候选标识。
- **零业务仓污染**：所有配置与状态账本均保存在目标仓库之外（`~/.config/gateforge/` 与 `~/.local/state/gateforge/`，或通过 `--config-root` / `--state-root` 指定独立私有目录）。

---

## 架构总览

```mermaid
flowchart LR
    OP["操作者 / 主会话<br/>(目标、范围、批准)"] --> CORE["GateForge 核心<br/>plan / register / receive / assess / rework / revoke"]
    CORE --> OBS["只读观察器<br/>Git 提交、补丁、范围与残留"]
    CORE --> DG["DispatchGuard<br/>显式 permit_id、单写者租约、epoch 栅栏"]
    DG --> CODEX["codex<br/>(支持强制只读沙箱)"]
    DG --> OC["opencode<br/>(opencode / opencode-go + 会话回读)"]
    DG --> AGY["agy<br/>(直连 CLI，不依赖 Orca)"]
    DG --> EXT["自定义智能体<br/>(运行时注册或 entry_points)"]
    CODEX & OC & AGY & EXT --> CORE
    CORE --> END["显式人工验收"]
```

分层职责、已退役模块与保留的历史安全保护详见 **[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)**。

---

## 快速上手

### 安装

```bash
# 从 main 安装（也可指定 GitHub Releases 中的任意 tag）
pip install git+https://github.com/AlexZhang19947/gateforge.git@main
gateforge --version
```

### 1. 本地被动协调（无需任何模型 CLI）

本地协调请使用独立、干净的私有 `--state-root`（不要与旧版 `state.db` 混用）。

```bash
gateforge --state-root /path/to/private-state plan --contract task.json --workspace /path/to/repo
gateforge --state-root /path/to/private-state register --contract task.json --workspace /path/to/repo --approve <CONTRACT_DIGEST>
gateforge --state-root /path/to/private-state receive <task_id> --input receipt.json --artifact patch.diff --workspace /path/to/repo
gateforge --state-root /path/to/private-state assess <task_id>
```

报告、补丁、自主提交、顺序独审、返工与证据包的完整示例见 **[`docs/LOCAL.md`](docs/LOCAL.md)**。如需将 Crossproof `.trace/` 产物以零侵入方式松耦合桥接至 M2 `receive` 信封，见 **[`skills/gateforge-crossproof/SKILL.md`](skills/gateforge-crossproof/SKILL.md)** 与 **[`scripts/crossproof_bridge.py`](scripts/crossproof_bridge.py)**。

### 2. 可插拔原生智能体检查

```bash
gateforge agents list
gateforge agents check --agent codex
gateforge agents check --agent opencode
gateforge agents check --agent agy
```

| 智能体 | 角色 | 强制只读 | 说明 |
| :--- | :--- | :---: | :--- |
| `codex` | `implement`, `review`, `plan` | 是（新建 exec） | 使用 `codex exec --ephemeral --json -s read-only\|workspace-write`。只读沙箱不等同于可核验的 M2 审查签收身份：`codex-cli 0.180.0` 的 `turn.completed` 省略 `model` 与 `turn_id`（只能作为未签收参考），`--ephemeral` 会话不落盘无法续聊返工，且 `exec resume` 不支持 `-s read-only`。 |
| `opencode` | `implement`, `plan` | 否 | 支持 `opencode` 与 `opencode-go`（`--model <provider/model>#<effort>`，Go 默认带 `--title GateForge`）；通过 `session.message.list` 回读真实 `actual_model` / `actual_variant`。 |
| `agy` | `plan`, `implement` | 否 | 直连 `agy --print --output-format json`（不依赖 Orca）；`--mode plan` 为建议式规划而非操作系统级只读沙箱。 |
| 自定义扩展 | 任意 | 自行声明 | 通过 `AgentRegistry.register(...)` 或 `gateforge.agents` entry point 接入。 |

### 3. 只读预检与风险评估

```bash
gateforge init --project my-app
gateforge doctor --project my-app
gateforge shadow-eval --project my-app --repo main --base HEAD~1 --head HEAD
```

外置配置模板与项目 profile 说明见 **[`docs/SETUP.zh-CN.md`](docs/SETUP.zh-CN.md)**。

---

## CLI 命令速查

| 命令 | 用途与说明 |
| :--- | :--- |
| `gateforge plan` / `register` / `receive` / `assess` / `rework` / `revoke` | 本地被动协调生命周期（`receive`、`assess`、`rework`、`revoke` 使用位置参数 `<task_id>`；零模型调用、零隐式联网）。 |
| `gateforge agents list` / `agents check --agent <name>` | 查看已注册智能体及真实能力声明（无硬编码枚举）。 |
| `gateforge init --project <id> [--original-route]` | 在外置 `~/.config/gateforge/` 初始化配置，不污染业务仓库，不覆盖已有 `models.json`。 |
| `gateforge doctor [--project <id>]` | 静态检查 Python、本机 CLI、`models.json` 与项目 profile。 |
| `gateforge shadow-eval --project <id> --repo <k> [--base <ref>] [--head HEAD] [--track fast\|standard\|heavy] [--write-report]` | 纯只读 Git diff 审计（高危路径、测试防篡改告警、密钥扫描）。 |
| `gateforge status [--task <id>] [--project <id>] [--reconcile]` | 查看本地任务或旧版 `state.db` 记录（`--reconcile` 纯只读）。 |
| `gateforge invocation inspect\|resolve <attempt>` / `usage <run_id>` | 旧版调用记录离线只读查看与脱敏用量核对。 |
| `gateforge abort <run_id>` / `supersede <run_id> --by <id>` / `quota reset\|hint` | 旧版运行中止/替换与模型池冷却提示。 |

> 原先的编排命令（`run`、`resume`、`discuss`、`drive`、`promote`、`verify`、`open-pr`）已退役并从 CLI 移除，历史实现存档于远端 tag [`v2-legacy-archive`](https://github.com/AlexZhang19947/gateforge/tree/v2-legacy-archive)。

---

## 安全边界

- **显式授权**：`DispatchGuard` 强制要求 `authorized=True` 与唯一 `permit_id`；按真实路径（解析符号链接）限制单工作区最多 1 个活跃写者；校验 `owner_epoch` 栅栏；拒绝取消后的迟到回写；超时/异常保持 `UNKNOWN`。
- **Fail-Closed 身份与来源**：`codex` 与 `opencode` 绝不用 `declared_model`、退出码 `0` 或正文 `"PASS"` 冒充真实身份与审查签收。缺少原生 `actual_model` 或 `turn_id` 的 `codex` 运行（含 `codex-cli 0.180.0` `exec --json`）明确保持未签收参考；`opencode` 内部 `retry`/`error` 流保持 `unknown` 并仅保留安全诊断信息，同时拒绝 `OPENCODE_DB=':memory:'` 假阳性。
- **零隐式副作用**：被动协调流程不代提交 Git、不跑 `--apply`、不代跑项目测试、不写入外部平台。
- **零依赖、零侵入**：纯 Python ≥3.10 标准库，所有状态与配置均置于业务仓库之外。
- **已核验交付防护**：工单同步逐项核验认领子操作并分页查询 linkback；清理流程强制核对归属与执行回执后才报 `cleaned`。

完整授权与安全边界见 **[`docs/DELIVERY.md`](docs/DELIVERY.md)**。

---

## 验证

- GitHub Actions 在每次推送与 PR 时于 Python **3.10 / 3.11 / 3.12** 上运行离线单元测试、安全护栏、适配器与仓库卫生检查套件。
- 覆盖被动本地协调、可插拔智能体（含零供应商导入 AST 检查、自定义智能体注册、并发 permit 竞态、符号链接工作区冲突与 OpenCode `session.message.list` 回读解析）、工单认领与清理护栏、历史 `UNKNOWN` 只读保护与仓库卫生（零第三方运行时依赖、零私有路径或密钥）。

## 共建与致谢

- **[@qdb0704](https://github.com/qdb0704)** — 多模型对抗验证机制共创与核心设计贡献者。
- **[@Anne2046168](https://github.com/Anne2046168)** — 首位社区用户、早期实战测试与真实使用反馈贡献者。

## 开源协议

[MIT](LICENSE)
