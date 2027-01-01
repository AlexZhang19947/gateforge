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

- **`codex`**：支持 `implement`、`review`、`plan`；新建 `--ephemeral` 的 `codex exec --json` 支持强制只读沙箱（`-s read-only`）。只读沙箱不等同于可核验的 M2 审查签收身份：`codex-cli 0.180.0` 在 `turn.completed` 中省略了 `model` 与 `turn_id`（`gateforge agents check --agent codex` 会给出离线告警），`--ephemeral` 会话不落盘无法用于返工续审，且 `codex exec resume` 无法强制 `-s read-only`。缺少原生 `actual_model` 或 `turn_id` 的运行必须保持未签收参考。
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

- **`gateforge doctor` 中的旧版 `delivery_matrix` 阻塞项**：`delivery_matrix` 评估的是已退役的 v2 编排槽位并保持 fail-closed。出现 `GO_BINDING_REQUIRED`、`GO_HOST_CUSTODY_UNAVAILABLE` 或 `CROSSPROOF_ISOLATION_REQUIRED` **并不**意味着 M3 `gateforge agents`（`opencode` / `opencode-go`）适配器或独立的 `scripts/crossproof_bridge.py` 桥接脚本不可用。请使用 `gateforge agents check --agent opencode` 检查活跃适配器，并参阅 [`LOCAL.md`](LOCAL.md)。
- **OpenCode 模型回读为空或状态为 `unknown`**：确认 OpenCode 使用持久化数据库（而非 `OPENCODE_DB=':memory:'`）；若上游发生 `retry`/`error`，查看安全诊断字段 `event_counts` 与 `error_kinds`。GateForge 坚持 fail-closed，绝不把 `declared_model` 冒充为 `actual_model`。
- **`codex` 缺少模型 / 回合标识**：`codex-cli 0.180.0` 的 `codex exec --json` 在任何参数下都会在 `turn.completed` 中省略 `model` 与 `turn_id`，且 `--ephemeral` 不持久化会话文件导致返工无法续审（`exec resume` 亦不支持 `-s read-only`）。`gateforge agents check --agent codex` 会明确提示 `CODEX_TURN_MODEL_UNAVAILABLE`；此类审查必须保持 `unsigned_reference`，绝不可伪造 `turn_id` 或凭 `-m` 请求模型、退出码 `0`、正文 `"PASS"` 予以签收。
- **GitHub 集成校验**：调用 `ops/issue_sync.py` 前请先运行 `gh auth login`（或设置 `GITHUB_TOKEN` / `GH_TOKEN`）。每个认领子操作都会单独核验，部分失败保持 `UNKNOWN`。
- **状态目录隔离**：本地被动协调请始终使用独立私有 `--state-root`，不要与旧版 `state.db` 混放。

完整安全与授权边界见 **[`DELIVERY.md`](DELIVERY.md)**。
