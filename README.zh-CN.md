<p align="center">
  <img src="docs/assets/banner.svg" alt="GateForge — 确定性多模型研发交付编排框架" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml"><img src="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/python-%3E%3D3.10-3776AB?style=flat&logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/runtime%20deps-0-10B981?style=flat" alt="零运行时依赖" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-08C?style=flat" alt="License: MIT" /></a>
</p>

<p align="center">
  <strong>别再往 <code>AGENTS.md</code> 里堆砌脆弱的 Prompt 警告——用确定性 SQLite 状态机、版本化契约与硬门禁锁死多模型交付质量。</strong>
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="skills/gateforge/SKILL.md">Agent Skill</a> ·
  <a href="#快速上手">快速上手</a> ·
  <a href="#失败路径验收矩阵a01a29">A01–A29 验收矩阵</a> ·
  <a href="#演进路线">演进路线</a>
</p>

---

## 为什么做 GateForge？

在真实多模型研发协作里，纯靠 Prompt 约束一定会撞上工程暗礁：创建 PR 中途崩溃导致重复开 PR、上游静默换模型破坏审查独立性、Agent 顺手削弱测试 fixture 强行过绿、编排脚本和状态文件把业务仓库弄得一团糟。

**GateForge** 将这些工程护栏全部下沉为**零第三方运行时依赖（纯 Python ≥3.10 标准库）**的确定性控制面：

| 常见故障模式 | 纯 Prompt 约束 | GateForge 确定性控制面 |
| :--- | :--- | :--- |
| `gh pr create` / `merge` 中途崩溃 | 重复开 PR 或盲目重试 | **外部副作用 WAL**（`INTENT_RECORDED → DISPATCHED → UNKNOWN → RECONCILE`）+ 远端回读对账 |
| 多控制器并发 / 人工接管编辑 | 竞态覆写与状态错乱 | **SQLite `owner_epoch` CAS 栅栏** + `takeover`/`handback` + 全序短租约锁 |
| Rebase 后审批失效 | 误用旧绿灯直接合入 | **统一 `candidate_id`**（`base + head + merge_tree + canonical_diff`）自动作废过期证据 |
| 上游静默替换弱模型 | 毫无察觉 | **Fail-Closed `verify_actual_model`** + 运行期冻结路由快照 |
| 删改测试 / 泄露密钥 | 大 diff 中极易漏检 | **`PreHandoffHook`**、AST/正则 `TamperGuard` 与强制落盘前 `Redactor` 脱敏 |
| 污染业务仓库 | 仓内堆满个人状态文件 | **业务仓零污染**：SQLite、CAS 与隔离 worktree 全部外置在仓库之外 |

---

## 核心架构

```mermaid
flowchart TD
    U["Headless CLI / 可选桌面宿主 (Orca)"] --> CORE["GateForge Core（纯 Python >=3.10 标准库，零依赖）"]

    subgraph CORE_BOX["单一事务控制面"]
        DB["SQLite state.db（正交 Phase x Status / 外部 WAL / 短租约锁 / owner_epoch）"]
        CTR["3 份版本化核心契约（task_contract / execution_handoff / verification_verdict）"]
        VER["验证护栏（PreHandoffHook / Grounding / Triage / TamperGuard / Redactor）"]
        RTE["逻辑槽位路由（运行期快照冻结 + Fail-Closed verify_actual_model）"]
    end

    CORE --> CORE_BOX
    CORE_BOX -->|"默认自动化后端"| CLI["无界面 CLI：Codex CLI / OpenCode CLI / 自定义 CLI 池"]
    CORE_BOX -->|"一等可选宿主"| HOST["OrcaHostAdapter：Antigravity (Gemini / Claude)、可视接管与决策门"]
    CORE_BOX -->|"可选外部集成"| EXT["GitHub REST · Staging 产物探针 · 工单追踪"]
```

---

## 智能体与运行时生态支持

GateForge 采用**双引擎架构**：无界面 CLI 作为默认自动化后端（零 UI 污染、开源通用），**Orca** 等桌面智能体宿主作为一等可选增强适配器。

| 智能体 / 运行时 | 支持状态 | 接入方式 |
| :--- | :--- | :--- |
| **Codex CLI** | 内置开箱即用（`CodexCliAdapter`） | 无界面强隔离执行（`--ephemeral`、`-s read-only`、reasoning effort） |
| **OpenCode CLI** | 内置开箱即用（`OpenCodeCliAdapter`） | 非交互 JSONL 事件流（`--auto --format json`，支持多模型供应商） |
| **Orca + Antigravity** | 内置开箱即用（`OrcaHostAdapter`） | 原生 `launch → send → wait → read` 驱动 Antigravity（Gemini / Claude）及可视接管 |
| **DSH (DeepSeek Harness)** | `doctor` 自动探测 · 可配置接入 | 通过 Orca Host 或无界面 CLI 池（`dsh --profile headless --json`）接入 |
| **Pi / Claude Code / Gemini CLI / Cursor** | 协议开放可插拔 | 通过 Orca Host 或在 `models.json` 挂接实现 `ExecutorAdapter` 的自定义 CLI 适配器 |

---

## 快速上手

Core 仅需 **Python ≥ 3.10**，**零第三方运行时依赖**：

```bash
git clone https://github.com/AlexZhang19947/gateforge.git
cd gateforge
pip install -e .

# 1. 初始化外置配置（~/.config/gateforge/），零业务仓污染
gateforge init --project my-app

# 2. 环境与配置体检（Python、本机 CLI、models.json 与项目 profile）
gateforge doctor --project my-app

# 3. 零副作用预演轨道判定、冻结路由快照与审批策略
gateforge run --project my-app --goal "Fix boundary validation" --dry-run

# 4. 对任意 Git diff 跑只读影子评估（不修改仓库、不阻断）
gateforge shadow-eval --project my-app --repo main --base HEAD~1 --head HEAD
```

### 仓内自带通用 Agent Skill

仓库自带极薄通用 Skill [`skills/gateforge/SKILL.md`](skills/gateforge/SKILL.md)，可直接在 **Antigravity、Orca、Codex、OpenCode、Claude Code、DSH、Pi** 等智能体中用自然语言一步路由到 `gateforge`。

---

## 失败路径验收矩阵（A01–A29）

所有核心不变量均已在 [`tests/test_acceptance_matrix.py`](tests/test_acceptance_matrix.py) 中通过纯离线故障注入自动化验证（零 API 费用、零网络依赖）：

- **WAL 与崩溃恢复（A01, A02, A17）**：建 PR 崩溃、合入超时、`RECONCILE` 中途崩溃、GitHub/Linear 部分失败的幂等回读对账；
- **并发与所有权栅栏（A03, A04, A05, A26, A28）**：活跃执行器未停拒绝 `takeover`、双控制器 `resume` 的 `owner_epoch` CAS、旧系统 PR 互斥、`handback` 保留轮次、全序短租约锁与单调时钟 TTL 回收；
- **候选完整性与发布门禁（A06–A09, A20, A25）**：基线变更自动作废旧审批、Staging 中途被覆盖标 `SUPERSEDED`、不可变镜像 `artifact_digest` 校验、生产 `mandatory_human` 硬拦截与 `hotfix` 授权通道；
- **验证护栏与防篡改（A10–A15, A19, A21, A22, A27, A29）**：禁止执行器自驳回阻塞项、测试 fixture 篡改告警、允许 diff 外 `HEAD` 溯源且不静默丢弃、`UNKNOWN` 分诊绝不自动转绿、`PreHandoffHook` 重试上限、强制脱敏、冻结路由快照与 fail-closed `verify_actual_model`。

本地运行全部 56 项测试（< 5 秒）：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

---

## 演进路线

- **v1.8.0 – v1.8.2（已完成）**：零依赖 SQLite + WAL + 全序锁 + 3 份核心契约 + 双引擎适配器 + 只读 `shadow-eval` + 端到端 `run --execute` / `resume` + A01–A29 故障注入验收矩阵。
- **v1.9（下一阶段）**：自动 `VERIFY` 独立审查闭环与 WAL 建 PR、Stage 0 `gateforge discuss` / `promote`（自动跨家族红队盲审）与容器隔离反例沙箱。
- **v2.0（规划中）**：单文件离线取证报告、基于真实样本的能效复盘，以及独立外挂 **Intake Trigger Bot**（自动只读侦察 Issue 反馈 + 人工授权触发交付）。

## 开源协议

[MIT](LICENSE)
