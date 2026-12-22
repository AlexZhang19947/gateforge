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

## 为什么选择 GateForge？

- **真正的多模型对抗，而非 AI 互相附和**：单模型自审容易放过自己的 Bug，多 Agent 群聊则常常陷入客套式“一致通过”。GateForge 通过**三层结构化对抗**，确保没有模型能靠话术糊弄过关。
- **把你已有的多模型订阅拧成一股绳**：一份外置 `models.json` 统一混排 Codex、OpenCode、Antigravity（Gemini / Claude）、DSH、Pi 与 Claude Code —— 高额度模型写常规代码，一旦命中高危路径自动升为 `heavy` 重装轨由前沿模型严审，并用 fail-closed `verify_actual_model` 拦截上游静默换模型。
- **崩溃不翻车、Rebase 不误合、生产必人工**：SQLite 外部 WAL 在 `resume` 时回读远端对账（绝不双 PR / 双合入）；Rebase 经 `candidate_id` 自动作废旧审批；AI 原地打转自动触发人工仲裁；生产上线硬锁 `mandatory_human`。
- **零依赖、零侵入业务仓库**：纯 Python ≥3.10 标准库，支持 macOS / Linux / Windows；所有状态、脱敏 CAS 与隔离 Worktree 全部外置在仓库之外。

### 纯 Prompt / 群聊多 Agent vs. GateForge

| 常见故障模式 | 纯 Prompt / 群聊多 Agent | GateForge 确定性控制面 |
| :--- | :--- | :--- |
| 自审放水 / 群聊互相附和 | 模型顺着前面话术点头，或自行驳回缺陷 | **三层多模型对抗**：跨家族盲审 `discuss`、剥离话术 `VERIFY`、容器反例一票否决 |
| 建 PR / 合入中途崩溃 | 重复开 PR 或盲目重试 | **外部副作用 WAL** + 幂等键 + `resume` 远端回读对账 |
| 多控制器并发 / 人工手改 | 竞态覆写、状态错乱 | **SQLite `owner_epoch` CAS 栅栏**、`takeover`/`handback` 与全序短租约锁 |
| Rebase 后旧审批失效 | 误用过期绿灯直接合入 | **统一 `candidate_id`** 自动作废过期审查与审批 |
| 上游静默降级换弱模型 | 毫无察觉 | **Fail-Closed `verify_actual_model`**、冻结路由快照与高危路径自动升轨 |
| 削弱测试 / 泄露密钥 / 死循环 | 大 diff 中极易漏检 | **`PreHandoffHook`**、`TamperGuard`、强制 `Redactor`、CI 分诊与震荡熔断 |

---

## 三层多模型对抗验证

1. **第一层 — 跨家族盲审（`gateforge discuss` / `promote`）**：写代码前，多个不同家族模型彼此隔离盲审同一方案（互不可见回复），提前暴露真实分歧与盲点，再将拍板项一键转为 `task_contract.v1`。
2. **第二层 — 剥离话术的纯证据裁判（`gateforge verify`）**：独立审查器**只看** `base..head` diff 与验收标准，绝不接收执行器自述草稿；所有缺陷锚定至 `HEAD`（无证据阻塞项升人工裁决、绝不静默丢弃），执行器无权自行驳回阻塞项。
3. **第三层 — 加固容器反例一票否决沙箱**：不可信 PoC 运行在 `--network=none --read-only --cap-drop=ALL --user 65534:65534` 无凭据容器中，**仅当**无超时证明 `base PASS → head FAIL` 时才获得一票否决权。

---

## 完整端到端闭环架构

```mermaid
flowchart LR
    IN["Issue / 需求想法<br/>(可选 GateForge Intake)"] --> S0["Stage 0：跨家族盲审<br/>与拆单 (RFC -> Contract)"]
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
- **模糊想法先盲审（Stage 0）**：*“先用 `gateforge discuss` 跨模型盲审「给导出接口加异步队列」的方案，定稿后再 `promote` 成交付单。”*
- **随时人工介入**：*“暂停当前 run 让我手改几行（`takeover`）”* → *“我改完了，`handback` 交还给 GateForge 继续跑。”*

### 方式 B：终端 CLI（macOS / Linux / Windows）
```bash
pip install git+https://github.com/AlexZhang19947/gateforge.git@v1.9.0
gateforge init --project my-app       # 自动探测本机智能体并打印 Next Steps
gateforge doctor --project my-app     # 检查 Python、CLI、models.json 与 profile
gateforge run --project my-app --goal "修复边界校验" --dry-run
gateforge shadow-eval --project my-app --repo main --base HEAD~1 --head HEAD
```

> **下一步 →** 智能体配置填空模板、4 套订阅抄作业配方与 Windows 说明见 **[`docs/SETUP.zh-CN.md`](docs/SETUP.zh-CN.md)**。

---

## 失败路径验收矩阵 A01-A29

全部核心不变量均在 [`tests/test_acceptance_matrix.py`](tests/test_acceptance_matrix.py) 中离线故障注入验证（Python 3.10 / 3.11 / 3.12 **77 项测试全绿**）：
- **WAL 与崩溃恢复（A01, A02, A17）** · **全序锁与 `owner_epoch` 栅栏（A03–A05, A26, A28）** · **候选与部署完整性（A06–A09, A20, A25）** · **对抗护栏与 Fail-Closed 校验（A10–A15, A19, A21, A22, A27, A29）**。

## 路线图与生态

- **v1.8 – v1.9（已完成）**：零依赖 SQLite WAL 底座、双引擎适配器、`shadow-eval`、`run --execute` / `verify` / `open-pr`、Stage 0 `discuss` / `promote` 与容器隔离反例沙箱。
- **独立生态外挂（已发布）**：[**GateForge Intake**](https://github.com/AlexZhang19947/gateforge-intake) —— 全自动只读 GitHub Issue 侦察 + 维护者 `gateforge:approved` 标签授权触发交付。
- **v2.0（下一阶段）**：单文件离线取证仪表盘与基于真实样本的能效复盘。

## 透明承诺与能力边界

- **无黑盒分配**：`gateforge init` 会明确说明探测到的工具、每个角色的模型与强度分配理由，以及诚实的对抗多样性评级（`cross_family` vs `same_family`）。
- **零遥测、零侵入**：仅 `allowed_providers` 白名单内的供应商接触项目上下文；落盘日志强制脱敏；业务仓库 0 新增个人文件。
- **明确红线**：绝不托管/上传 API Key、绝不绕过分支保护、绝不自动部署生产（硬锁 `mandatory_human`）、绝不在无加固无网容器时自动执行不可信反例代码。

## 共建与致谢

- **[@qdb0704](https://github.com/qdb0704)** — 多模型对抗验证机制共创与核心设计贡献者。
- **[@Anne2046168](https://github.com/Anne2046168)** — 首位社区用户、早期实战测试与真实使用反馈贡献者。

## 开源协议
[MIT](LICENSE)
