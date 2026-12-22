<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.svg" />
    <img src="docs/assets/banner-light.svg" alt="GateForge — 面向 AI 编程智能体的防漂移交付流水线" width="100%" />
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
  <strong>面向 AI 编程智能体的防漂移交付流水线</strong> —— 在隔离 Worktree 中统一编排 Codex / OpenCode / Antigravity / DSH / Pi，用确定性硬门禁（而非脆弱的 Prompt）守住每一笔代码合入。
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="docs/SETUP.md">配置指南</a> ·
  <a href="skills/gateforge/SKILL.md">Agent Skill</a> ·
  <a href="https://github.com/AlexZhang19947/gateforge-intake">GateForge Intake</a> ·
  <a href="#失败路径验收矩阵-a01-a29">A01-A29 验收矩阵</a>
</p>

---

## 为什么选择 GateForge？

- **把已有的多模型订阅拧成一股绳**：一份外置 `models.json` 混排 Codex、OpenCode、Antigravity（Gemini / Claude）、DSH、Pi 与 Claude Code —— 高额度模型写码、前沿模型独立审查，并用 fail-closed `verify_actual_model` 拦截上游静默换模型。
- **崩溃不翻车、合入不出错**：SQLite 外部 WAL 在 `resume` 时回读远端对账（绝不双 PR / 双合入）；Rebase 经 `candidate_id` 自动作废旧审批；生产发布硬锁 `mandatory_human`。
- **零依赖、零侵入你的业务仓库**：纯 Python ≥3.10 标准库，支持 macOS / Linux / Windows；所有状态、CAS 与隔离 Worktree 全部外置在仓库之外。

---

## 快速上手

### 方式 A：智能体一句话接入（推荐）
将 [`skills/gateforge/SKILL.md`](skills/gateforge/SKILL.md) 装入你的智能体（**Antigravity / Orca / Codex / OpenCode / Claude Code / DSH / Pi**），直接发送：

> *“帮我从 `https://github.com/AlexZhang19947/gateforge` 安装 GateForge，运行 `gateforge init --project my-app` 自动探测本机智能体，用 `gateforge doctor` 体检并 `--dry-run` 预演一次交付计划（不要往我的仓库里加任何文件）。”*

### 方式 B：终端 CLI（macOS / Linux / Windows）
```bash
pip install git+https://github.com/AlexZhang19947/gateforge.git@v1.9.0
gateforge init --project my-app       # 自动探测本机智能体并打印 Next Steps
gateforge doctor --project my-app     # 检查 Python、CLI、models.json 与 profile
gateforge run --project my-app --goal "修复边界校验" --dry-run
```

> **下一步 →** 各订阅组合抄作业模板（纯 Codex / 纯 Claude / 双引擎 / Orca + Antigravity）与 Windows 路径说明见 **[`docs/SETUP.md`](docs/SETUP.md)**。

---

## 核心架构与能力

```mermaid
flowchart LR
    U["Headless CLI / Orca 驾驶舱"] --> CORE["GateForge Core（SQLite WAL · 全序锁 · 3 份契约 · 护栏）"]
    CORE --> CLI["内置 CLI：Codex · OpenCode"]
    CORE --> HOST["内置宿主：Orca + Antigravity (Gemini / Claude)"]
    CORE --> PLUG["开放可插拔：DSH · Pi · Claude Code · Gemini CLI"]
    CORE --> EXT["GitHub REST · Staging 产物探针"]
```

- **只读影子体检**：`gateforge shadow-eval` 零修改检测高危路径、测试防篡改与脱敏密钥定位。
- **隔离交付与独立审查**：`gateforge run --execute` 在外部 worktree 编码；`gateforge verify` 彻底隔离执行器自述；`gateforge open-pr --execute` 经 WAL 幂等开 PR。
- **Stage 0 与反例沙箱**：`gateforge discuss` / `promote` 跑跨家族盲审与 RFC 拆单；反例在 `--network=none --read-only` 加固容器内验证 `base PASS → head FAIL`。

---

## 失败路径验收矩阵 A01-A29

全部核心不变量均在 [`tests/test_acceptance_matrix.py`](tests/test_acceptance_matrix.py) 中离线故障注入验证（Python 3.10 / 3.11 / 3.12 **74 项测试全绿**）：
- **WAL 与崩溃恢复（A01, A02, A17）** · **全序锁与 `owner_epoch` 栅栏（A03–A05, A26, A28）** · **候选与部署完整性（A06–A09, A20, A25）** · **验证护栏与防静默降级（A10–A15, A19, A21, A22, A27, A29）**。

## 路线图与生态

- **v1.8 – v1.9（已完成）**：零依赖 SQLite WAL 底座、双引擎适配器、`shadow-eval`、`run --execute` / `verify` / `open-pr`、Stage 0 `discuss` / `promote` 与容器隔离反例沙箱。
- **独立生态外挂（已发布）**：[**GateForge Intake**](https://github.com/AlexZhang19947/gateforge-intake) —— 全自动只读 GitHub Issue 侦察 + 维护者 `gateforge:approved` 标签授权触发交付。
- **v2.0（下一阶段）**：单文件离线取证报告与基于真实样本的能效复盘。

## 开源协议
[MIT](LICENSE)
