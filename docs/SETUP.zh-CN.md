# GateForge 配置与接入指南

GateForge 将所有配置与状态放在目标仓库之外，避免污染业务工作区或意外提交秘密信息。

- **配置根目录**（默认 `~/.config/gateforge/`，可用 `--config-root` 覆盖）：`models.json` 与 `profiles/<project>.json`
- **状态根目录**（默认 `~/.local/state/gateforge/`，可用 `--state-root` 覆盖）：SQLite 账本与本地任务记录

> 进行本地被动协调时，请使用**独立、干净的私有 `--state-root`**，不要与旧版 `state.db` 混用。

---

## 1. 安装

```bash
pip install git+https://github.com/AlexZhang19947/gateforge.git@main
gateforge --version
```

要求 **Python ≥ 3.10**，零第三方运行时依赖。

---

## 2. 检查可用原生智能体

```bash
gateforge agents list
gateforge agents check --agent codex
gateforge agents check --agent opencode
gateforge agents check --agent agy
```

内置适配器：

- **`codex`**：支持 `implement`、`review`、`plan`；支持强制只读沙箱（`-s read-only`）与 `--ephemeral`；`resume` 需显式传 `session_id`。
- **`opencode`**：支持 `implement`、`plan`，兼容 `opencode` 与 `opencode-go` 渠道（`--model <provider/model>#<effort>`，Go 默认带 `--title GateForge`）；`supports_read_only=False`；事件流缺少模型字段时会通过 `session.message.list` 回读真实 `actual_model` / `actual_variant`（需使用持久化 OpenCode DB，拒绝 `OPENCODE_DB=':memory:'`）。
- **`agy`**：直连 `agy --print --output-format json`（不依赖 Orca）；`--mode plan` 为建议式规划，因此 `supports_read_only=False`。
- **自定义智能体**：通过 `AgentRegistry.register(...)` 或 `gateforge.agents` entry point 接入，无需修改核心代码或 CLI 枚举。

如需让宿主智能体自动遵循 GateForge CLI 路由，可将 [`skills/gateforge/SKILL.md`](../skills/gateforge/SKILL.md) 装入智能体技能目录。

---

## 3. 初始化外置项目配置

```bash
gateforge init --project my-app
gateforge doctor --project my-app
```

`init` 会创建 `~/.config/gateforge/profiles/my-app.json`，并仅在 `models.json` 不存在时初始化（绝不覆盖已有文件）。仅当你明确需要为**新建**配置套用内置模板时才传 `--original-route`。

### `models.json` 说明

完整示例见 [`profiles.example/models.example.json`](../profiles.example/models.example.json)。每个 pool 定义：

- `engine`：`cli` 或 `host`
- `provider` 与 `family`
- `command`（`cli` 类型必填，例如 `["codex", "exec"]` 或 `["opencode", "run", "--standalone", "--format", "json"]`）
- `allowed_data_tiers`（例如 `["public", "private"]`）

### `profiles/<project>.json` 说明

完整示例见 [`profiles.example/open-source-lib.json`](../profiles.example/open-source-lib.json) 与 [`profiles.example/two-stage-fullstack.json`](../profiles.example/two-stage-fullstack.json)。常用核心字段：

```json
{
  "schema_version": "profile.v1",
  "project_id": "my-app",
  "data_tier": "public",
  "repos": {
    "main": {
      "repo_id": "github:your-org/my-app",
      "local_path": "/path/to/my-app",
      "default_base_branch": "main"
    }
  },
  "release_topology": {
    "mode": "trunk_based",
    "production_branch": "main",
    "production_gate": "mandatory_human",
    "trunk_merge_triggers_production": false
  }
}
```

### 运行只读预检与 Diff 审计

```bash
gateforge doctor --project my-app
gateforge shadow-eval --project my-app --repo main --base HEAD~1 --head HEAD
```

给 `shadow-eval` 加 `--write-report` 可将报告写入外置状态目录。

---

## 4. 本地被动协调

任务登记、报告/补丁/提交交接、顺序独立审查、返工授权与撤销的完整说明见 **[`LOCAL.md`](LOCAL.md)**。

常用命令速查（`receive`、`assess`、`rework`、`revoke` 的 `<task_id>` 为位置参数）：

```bash
gateforge --state-root /path/to/private-state plan --contract task.json [--workspace /path/to/repo]
gateforge --state-root /path/to/private-state register --contract task.json --approve <CONTRACT_DIGEST> [--previous <OLD_DIGEST>] [--carry-review <REF>] [--workspace /path/to/repo]
gateforge --state-root /path/to/private-state receive <task_id> --input receipt.json [--artifact <file>] [--attest <REFERENCE>] [--workspace /path/to/repo]
gateforge --state-root /path/to/private-state assess <task_id>
gateforge --state-root /path/to/private-state rework <task_id> --approve <REVIEW_DIGEST>
gateforge --state-root /path/to/private-state revoke <task_id> --approve <CONTRACT_DIGEST>
gateforge --state-root /path/to/private-state status --task <task_id>
```

---

## 5. 旧版账本查看、用量核对与控制

以下命令仅面向既有旧版 `state.db` 账本：

```bash
gateforge status [--project <id>] [--reconcile]
gateforge invocation inspect <attempt> [--native-snapshot <path>]
gateforge invocation resolve <attempt> [--native-snapshot <path>] [--evidence <path>] [--decision <d>]
gateforge usage <run_id> [--rates <rates.v1.json>] [--billing <billing.v1.json>]
gateforge abort <run_id> [--reason <text>]
gateforge supersede <run_id> --by <other_run_id>
gateforge quota reset <pool>
gateforge quota hint <pool=pct>
```

- `status --reconcile` 纯只读（仅检查 PID、worktree 与 WAL，不修改数据库或工作树）。
- 当前版本不开放 `invocation resolve --apply`。
- 可选 `--rates`（`rates.v1`，上限 1 MiB）与 `--billing`（`billing.v1`，权限 `0600`，上限 1 MiB）仅在本地读取。
- 原先的编排命令（`run`、`resume`、`discuss`、`drive`、`promote`、`verify`、`open-pr`）已退役并从 CLI 移除，历史实现存档于远端 tag [`v2-legacy-archive`](https://github.com/AlexZhang19947/gateforge/tree/v2-legacy-archive)。

---

## 6. 常见问题排查

- **OpenCode 模型回读为空或状态为 `unknown`**：确认 OpenCode 使用持久化数据库（而非 `OPENCODE_DB=':memory:'`）；若上游发生 `retry`/`error`，查看安全诊断字段 `event_counts` 与 `error_kinds`。GateForge 坚持 fail-closed，绝不把 `declared_model` 冒充为 `actual_model`。
- **`codex` 未返回模型标识**：部分 CLI 版本的 `turn.completed` 省略了 `model`/`turn_id`，应如实视为未证实而非伪造身份字段。
- **GitHub 集成校验**：调用 `ops/issue_sync.py` 前请先运行 `gh auth login`（或设置 `GITHUB_TOKEN` / `GH_TOKEN`）。每个认领子操作都会单独核验，部分失败保持 `UNKNOWN`。
- **状态目录隔离**：本地被动协调请始终使用独立私有 `--state-root`，不要与旧版 `state.db` 混放。

完整安全与授权边界见 **[`DELIVERY.md`](DELIVERY.md)**。
