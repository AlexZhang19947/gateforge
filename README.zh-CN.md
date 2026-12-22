<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.svg" />
    <img src="docs/assets/banner-light.svg" alt="GateForge — 多模型对抗验证 × 防漂移确定性交付控制面" width="100%" />
  </picture>
</p>

<p align="center">
  <a href="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml"><img src="https://github.com/AlexZhang19947/gateforge/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/python-%3E%3D3.10-3776AB?style=flat&logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/runtime%20deps-0-10B981?style=flat" alt="零运行时依赖" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-08C?style=flat" alt="License: MIT" /></a>
</p>

<p align="center">
  <strong>多模型对抗验证 × 防漂移确定性交付控制面。</strong><br/>
  别让单个 AI 自写自审“自己给自己盖章”，也别让多 Agent 群聊失控跑偏。GateForge 在隔离 Worktree 中统一编排 Codex / OpenCode / Antigravity / DSH / Pi，用 <strong>跨家族盲审、剥离自述的独立裁判、无网沙箱反例一票否决与 SQLite WAL 崩溃对账</strong> 守住每一笔代码合入。<br/>
  任意终端与智能体均可无界面直跑；搭配 <a href="https://github.com/stablyai/orca"><strong>Orca</strong></a> 更可获得开箱即用的可视化多智能体操控台体验。
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="skills/gateforge/SKILL.md">Agent Skill</a> ·
  <a href="#三层多模型对抗机制">多模型对抗</a> ·
  <a href="#快速上手">快速上手</a> ·
  <a href="#失败路径验收矩阵-a01-a29">A01-A29 验收矩阵</a> ·
  <a href="#演进路线">演进路线</a>
</p>

---

## 为什么开发者选择 GateForge？

- **真正的多模型对抗，而不是“AI 互相点赞”**：单模型自审容易“自己给自己放行”，多 Agent 群聊又常陷入“后发顺从先发”的客套幻觉。GateForge 内置**三层硬对抗机制**：彼此不可见的跨家族盲审（`discuss`）、剥离执行器辩解只看 Diff 的独立裁判（`VERIFY` Tribunal），以及在无网只读容器里必须实跑通过 **`base PASS → head FAIL`** 才获一票否决权的 Crossproof 反例沙箱。
- **把你已有的多模型订阅拧成一股绳**：一份外置 `models.json` 统一调度 Codex、OpenCode、Antigravity（Gemini / Claude）、DSH 与 Pi —— 常规代码由高性价比大额度模型提速降本，一旦实际 Diff 触碰高危路径，控制面自动原地从 `standard` 升轨至 `heavy` 并切换前沿审查模型，且用 fail-closed `verify_actual_model` 严防上游静默降级。
- **故障不翻车、死循环即熔断**：建 PR 或合入中途断网/崩溃，恢复时经 SQLite WAL 自动回读远端对账，绝不重复开 PR 或双合入；Rebase 自动作废旧审批；CI 智能分诊精准区分代码缺陷与基线故障；AI 来回改出重复 diff 自动触发震荡熔断（`ARBITRATION_REQUIRED`）；生产发布硬锁人工拍板。
- **零依赖、零侵入业务仓库，10 秒只读试跑**：纯 Python >=3.10 标准库，一行 `pip install` 即用，所有状态、脱敏 CAS 与隔离 Worktree 全在业务仓之外，先用纯只读 `gateforge shadow-eval` 零风险体验。

### 纯 Prompt / 群聊多 Agent vs. GateForge

| 常见故障模式 | 纯 Prompt / 群聊式多 Agent | GateForge 确定性控制面 |
| :--- | :--- | :--- |
| 自写自审 / 模型客套从众 | 后发模型顺从先发话术，或执行器自行放行阻塞项 | **三层多模型对抗**：跨家族盲审 `discuss` + 剥离自述的独立裁判 + 容器 Crossproof 实证一票否决 |
| `gh pr create` / `merge` 中途崩溃 | 重复开 PR 或盲目重试 | **外部副作用 WAL**（`INTENT_RECORDED → DISPATCHED → UNKNOWN → RECONCILE`）+ 远端回读对账 |
| 多控制器并发 / 人工接管编辑 | 竞态覆写与状态错乱 | **SQLite `owner_epoch` CAS 栅栏** + `takeover`/`handback` + 全序短租约锁 |
| Rebase 后审批失效 | 误用旧绿灯直接合入 | **统一 `candidate_id`**（`base + head + merge_tree + canonical_diff`）自动作废过期证据 |
| 上游静默替换弱模型 / 漏判高危改动 | 毫无察觉 | **Fail-Closed `verify_actual_model`** + 冻结路由快照 + 命中高危路径自动升重装轨 |
| 删改测试 / 泄露密钥 / 无限修循环 | 大 diff 中极易漏检或死循环烧额度 | **`PreHandoffHook`**、`TamperGuard`、强制 `Redactor`、CI 失败分诊（`UNKNOWN` 绝不自动转绿）与震荡熔断 |
| 污染业务仓库 | 仓内堆满个人状态文件 | **业务仓零污染**：SQLite、CAS 与隔离 worktree 全部外置在仓库之外 |

---

## 三层多模型对抗机制

市面上大多数多 Agent 框架让模型互相看上下文、靠“口水辩论”达成一致。GateForge 用**信息隔离、源码溯源与可复现执行证据**取代嘴炮：

| 对抗层级 | 硬机制 | 终结的典型失效 |
| :--- | :--- | :--- |
| **Stage 0 · 跨家族盲审（`gateforge discuss`）** | 并发调用不同模型家族，仅喂入议题与只读仓库上下文，**参与者彼此完全看不到对方回复**；汇总输出共识、分歧矩阵与盲点，定稿后经 `gateforge promote` 一键拆解为 `task_contract.v1`。 | 动笔写第一行代码前就暴露架构盲区，消灭“先发言定调、后发言附和”的从众幻觉。 |
| **Stage 2 · 信息隔离独立裁判（`VERIFY` Tribunal）** | `slot:auditor` 只收到控制面直接生成的 `base..head` diff 与 `acceptance_criteria`，**彻底剥离执行器自述**；所有阻塞项强制锚定 `HEAD` 源码行号与哈希（未锚定升级 `ARBITRATION_REQUIRED` 绝不静默丢弃）；硬禁执行器自驳回；重复 diff 自动触发震荡熔断。 | 防止执行器用漂亮话术“说服”审查器放行缺陷，终结 AI 来回改崩的死循环。 |
| **Stage 2+ · 无网沙箱反例一票否决（`challenger_sandbox`）** | 挑战者提交的反例脚本必须在强隔离容器（`--network=none`、`--read-only`、`--cap-drop=ALL`、`--user 65534:65534`、`no-new-privileges`、只读挂载、零宿主机凭据）中实跑，且**仅当严格满足 `base_sha PASS → head_sha FAIL` 且未超时**才赋予 `VALIDATED_COUNTEREXAMPLE`（`veto_power=True`）。 | 杜绝审查器凭空捏造 Bug 或无休止口水争论 —— 拿得出可复现失败证据才有一票否决权。 |

---

## 核心架构

```mermaid
flowchart TD
    U["Headless CLI / 可选桌面宿主 (Orca)"] --> CORE["GateForge Core（纯 Python >=3.10 标准库，零依赖）"]

    subgraph CORE_BOX["单一事务控制面"]
        DB["SQLite state.db（正交 Phase x Status / 外部 WAL / 短租约锁 / owner_epoch）"]
        CTR["3 份版本化核心契约（task_contract / execution_handoff / verification_verdict）"]
        VER["多模型对抗与验证护栏（跨家族盲审 / 隔离裁判 / Crossproof 沙箱 / Grounding / Triage / TamperGuard / Redactor）"]
        RTE["逻辑槽位路由（运行期快照冻结 / 风险自动升轨 / Fail-Closed verify_actual_model）"]
    end

    CORE --> CORE_BOX
    CORE_BOX -->|"默认自动化后端"| CLI["无界面 CLI：Codex CLI / OpenCode CLI / 自定义 CLI 池"]
    CORE_BOX -->|"一等可选宿主"| HOST["OrcaHostAdapter：Antigravity (Gemini / Claude)、可视接管与决策门"]
    CORE_BOX -->|"可选外部集成"| EXT["GitHub REST · Staging 产物探针 · 工单追踪"]
```

---

## 智能体与运行时生态支持

GateForge 将**交互入口（Control Surface）**（任意终端、支持 Skill 的智能体，或首推可视化多智能体桌面工作台 **[Orca](https://github.com/stablyai/orca)**）与**底层执行引擎（Execution Engines）**（默认无界面 CLI，并内置一等 `OrcaHostAdapter`）解耦：

| 智能体 / 运行时 | 支持状态 | 接入方式 |
| :--- | :--- | :--- |
| **Codex CLI** | 内置开箱即用（`CodexCliAdapter`） | 无界面强隔离执行（`--ephemeral`、`-s read-only`、reasoning effort） |
| **OpenCode CLI** | 内置开箱即用（`OpenCodeCliAdapter`） | 非交互 JSONL 事件流（`--auto --format json`，支持多模型供应商） |
| **[Orca](https://github.com/stablyai/orca) + Antigravity** | 内置开箱即用（`OrcaHostAdapter`）· 推荐宿主 | 一等桌面操控台，原生 `launch → send → wait → read` 驱动 Antigravity（Gemini / Claude）与可视化接管 |
| **DSH (DeepSeek Harness)** | `doctor` 自动探测 · 可配置接入 | 通过 Orca Host 或无界面 CLI 池（`dsh --profile headless --json`）接入 |
| **Pi / Claude Code / Gemini CLI / Cursor** | 协议开放可插拔 | 通过 Orca Host 或在 `models.json` 挂接实现 `ExecutorAdapter` 的自定义 CLI 适配器 |

---

## 快速上手

Core 仅需 **Python ≥ 3.10**，**零第三方运行时依赖**。支持两种上手方式：

### 方式 A：智能体一句话接入（推荐）

适用于 **Antigravity、[Orca](https://github.com/stablyai/orca)、Claude Code、Codex、OpenCode、DSH、Pi** 等任意支持 Skill 的智能体：

> **推荐最佳体验 — [Orca](https://github.com/stablyai/orca)**：将 [`skills/gateforge/SKILL.md`](skills/gateforge/SKILL.md) 放入 `~/.agents/skills/gateforge/SKILL.md` 后，即可在一个对话窗口中用自然语言驱动 GateForge，同时在旁边并行查看隔离 Worktree、Diff、终端与可视化 `takeover` 接管，且内置 `OrcaHostAdapter` 开箱即用。其他任意支持 Skill 的智能体同样无缝适用。

1. 将仓内技能 [`skills/gateforge/SKILL.md`](skills/gateforge/SKILL.md) 放入智能体的 Skills 目录（例如 `~/.agents/skills/gateforge/SKILL.md`）；
2. 直接把下面这句话发给你的智能体：

> *“帮我从 `https://github.com/AlexZhang19947/gateforge` 安装 GateForge（`v1.9.0`），在 `~/.config/gateforge/` 初始化当前项目的外置配置（不要往项目仓库里加任何文件），跑一遍 `gateforge doctor`，再帮我 `--dry-run` 预演一次交付计划。”*

### 方式 B：终端 CLI 直跑（适合脚本、CI 或命令行党）

```bash
# 一行安装最新正式版（零第三方依赖）
pip install git+https://github.com/AlexZhang19947/gateforge.git@v1.9.0

# 1. 初始化外置配置（~/.config/gateforge/），零业务仓污染
gateforge init --project my-app

# 2. 环境与配置体检（Python、本机 CLI、models.json 与项目 profile）
gateforge doctor --project my-app

# 3. 零副作用预演轨道判定、冻结路由快照与审批策略
gateforge run --project my-app --goal "Fix boundary validation" --dry-run

# 4. 对任意 Git diff 跑只读影子评估（不修改仓库、不阻断）
gateforge shadow-eval --project my-app --repo main --base HEAD~1 --head HEAD
```

---

## 日常真实使用案例

### 场景 1：写代码前先做跨家族红队盲审
- **你在对话里说**：“用 `gateforge discuss` 让不同模型家族盲审一下这套鉴权轮换方案，把拍板的条目一键 `promote` 成任务契约。”
- **GateForge 实际做什么**：并发向不同模型家族发起完全隔离的只读盲审（互不可见回复），脱敏落盘包含共识、分歧与盲点的 RFC 产物，再通过 `gateforge promote` 将批准项转为 `task_contract.v1`（全程不碰业务仓）。
- **你得到的保障**：在写出 1,500 行 AI 代码之前就把架构隐患和边界分歧提前打穿。

### 场景 2：零风险先体检（只读影子评估）
- **你在对话里说**：“用 GateForge 对后端最近一次提交跑一次只读影子评估，看看有没有高危改动或误报。”
- **GateForge 实际做什么**：执行 `gateforge shadow-eval --project my-app --repo backend --base HEAD~1 --head HEAD`（不改代码、零模型费用）。
- **你得到的保障**：秒级获知高危路径命中、测试用例被删/fixture 被改告警（`tamper_warnings`），以及只报文件名+规则名的脱敏密钥定位。

### 场景 3：隔离 Worktree 多模型交付 + 风险自动升轨 + 独立裁判
- **你在对话里说**：“用 GateForge 接一个标准任务修复边界校验，先 `--dry-run` 给我看轨道和模型路由，我确认后再执行。”
- **GateForge 实际做什么**：`--dry-run` 零副作用输出冻结路由快照 → 确认后 `--execute` 在 `~/.local/state/gateforge/worktrees/` 建隔离 worktree，调高性价比模型写码、fail-closed 校验 `verify_actual_model`、自动在独立分支 commit、跑 `PreHandoffHook` 本地单测并脱敏落 CAS；若命中高危路径自动升重装轨，随后仅将 `base..head` diff 与验收标准交给独立 `slot:auditor` 裁决。
- **你得到的保障**：主工作树全程 100% 干净，审查器不会被执行器的话术带偏，所有契约与证据落盘 SQLite 可追溯。

### 场景 4：断网崩溃恢复 & 人工随时接管
- **你在对话里说**：“刚才建 PR 时断网了，帮我 `gateforge resume` 对账恢复；或者先暂停当前单，我自己手改两行。”
- **GateForge 实际做什么**：`resume` 自动扫描非终态 WAL 记录（`INTENT_RECORDED / DISPATCHED / UNKNOWN / RECONCILE`）并回读远端事实，绝不重复开 PR 或双合入；`takeover` 确认旧执行器已停写并递增 `owner_epoch`，`handback` 重跑门禁、保留原审查轮次且标记人工提交防误触发 AI 震荡熔断。

---

## 失败路径验收矩阵 A01-A29

所有核心不变量均已在 [`tests/test_acceptance_matrix.py`](tests/test_acceptance_matrix.py) 中通过纯离线故障注入自动化验证（零 API 费用、零网络依赖）：

- **WAL 与崩溃恢复（A01, A02, A17）**：建 PR 崩溃、合入超时、`RECONCILE` 中途崩溃、GitHub/Linear 部分失败的幂等回读对账；
- **并发与所有权栅栏（A03, A04, A05, A26, A28）**：活跃执行器未停拒绝 `takeover`、双控制器 `resume` 的 `owner_epoch` CAS、旧系统 PR 互斥、`handback` 保留轮次、全序短租约锁与单调时钟 TTL 回收；
- **候选完整性与发布门禁（A06–A09, A20, A25）**：基线变更自动作废旧审批、Staging 中途被覆盖标 `SUPERSEDED`、不可变镜像 `artifact_digest` 校验、生产 `mandatory_human` 硬拦截与 `hotfix` 授权通道；
- **对抗验证护栏与防篡改（A10–A15, A19, A21, A22, A27, A29）**：禁止执行器自驳回阻塞项、测试 fixture 篡改告警、允许 diff 外 `HEAD` 溯源且不静默丢弃、`UNKNOWN` 分诊绝不自动转绿、`PreHandoffHook` 重试上限、强制脱敏、冻结路由快照与 fail-closed `verify_actual_model`。

本地运行全部 68 项测试（< 5 秒）：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

---

## 演进路线

- **v1.8.0 – v1.8.2（已完成）**：零依赖 SQLite + WAL + 全序锁 + 3 份核心契约 + 双引擎适配器 + 只读 `shadow-eval` + 端到端 `run --execute` / `resume` + A01–A29 故障注入验收矩阵。
- **v1.9.0（已完成）**：自动 `VERIFY` 独立审查闭环与 WAL 幂等建 PR、Stage 0 `gateforge discuss` / `promote`（跨家族盲审与 RFC 拆单）与容器强隔离 Crossproof 反例验证沙箱（68/68 测试全绿）。
- **v2.0（下一阶段）**：单文件离线取证报告、基于真实样本的能效复盘，以及独立外挂 **Intake Trigger Bot**（`gateforge-intake`：自动只读侦察 Issue 反馈 + 维护者授权触发交付）。

## 开源协议

[MIT](LICENSE)
