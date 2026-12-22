# GateForge 配置与接入指南

2 分钟把你已有的 AI 订阅和本地项目接入 GateForge（支持 macOS / Linux / Windows，零业务仓污染）。

---

## 1. 最快上手：复制模板发给你的智能体代配（推荐）

把下面 3 处 `<占位符>` 替换成你的实际情况，直接发给 **Antigravity、Orca、Codex、OpenCode、Claude Code、DSH 或 Pi**：

```text
请帮我安装并配置 GateForge，不要往我的业务仓库里添加任何个人配置文件：
1. 从 https://github.com/AlexZhang19947/gateforge 安装 GateForge（Python >= 3.10，零第三方运行时依赖）。
2. 运行 `gateforge init --project <你的项目名>` 自动探测我本机已安装的智能体与 CLI。
3. 按我的实际订阅更新 `~/.config/gateforge/models.json`：
   - 我拥有的订阅/智能体：<例如：Codex + OpenCode / 仅 Claude Code / Orca + Antigravity + Codex>
   - 负责写码的模型（slot:coder）：<例如：opencode-go/deepseek-v4.1-flash 或 gpt-6.3-astra>
   - 负责独立审查的模型（slot:auditor）：<例如：gpt-6.3-astra 或 claude-opus-5-5>
4. 更新 `~/.config/gateforge/profiles/<你的项目名>.json`：
   - 本地仓库路径：<例如：/path/to/my-repo 或 C:\Users\me\code\my-repo>
   - 分支模式：<trunk_based（单主干 main）或 two_stage_promotion（develop -> main）>
   - 本地 L1 自检命令：<例如：pytest -q 或 npm test>
5. 运行 `gateforge doctor --project <你的项目名>` 和 `gateforge run --project <你的项目名> --goal "冒烟预演" --dry-run`，把探测到的角色绑定和预演计划汇报给我。
```

> **全平台说明**：`~/.config/gateforge/` 在 Windows 下自动解析为 `%USERPROFILE%\.config\gateforge\`；`chmod 600` 仅在 macOS / Linux 下需要。

---

## 2. 常见订阅 `models.json` 抄作业模板（手动微调参考）

随时修改 `~/.config/gateforge/models.json` 即可全局热换模型，无需改动任何业务仓代码。

### 配方 A：只有 Codex（单订阅）
```json
{
  "schema_version": "models.v1",
  "pools": {
    "codex": { "engine": "cli", "provider": "openai", "family": "openai", "command": ["codex", "exec"], "allowed_data_tiers": ["public", "private"] }
  },
  "slots": {
    "slot:coordinator": { "pool": "codex", "model": "gpt-6.3-astra", "effort": "medium" },
    "slot:coder":       { "pool": "codex", "model": "gpt-6.3-astra", "effort": "medium" },
    "slot:auditor":     { "pool": "codex", "model": "gpt-6.3-astra", "effort": "high" }
  }
}
```

### 配方 B：只有 Claude Code（单订阅）
```json
{
  "schema_version": "models.v1",
  "pools": {
    "claude_cli": { "engine": "cli", "provider": "anthropic", "family": "anthropic", "command": ["claude", "-p"], "allowed_data_tiers": ["public", "private"] }
  },
  "slots": {
    "slot:coordinator": { "pool": "claude_cli", "model": "claude-sonnet-5-5", "effort": "medium" },
    "slot:coder":       { "pool": "claude_cli", "model": "claude-sonnet-5-5", "effort": "medium" },
    "slot:auditor":     { "pool": "claude_cli", "model": "claude-opus-5-5",   "effort": "high" }
  }
}
```

### 配方 C：双引擎混排（OpenCode 写码 + Codex 独立审查）
```json
{
  "schema_version": "models.v1",
  "pools": {
    "opencode": { "engine": "cli", "provider": "opencode", "family": "deepseek", "command": ["opencode", "run", "--auto", "--format", "json"], "allowed_data_tiers": ["public", "private"] },
    "codex":    { "engine": "cli", "provider": "openai",   "family": "openai",   "command": ["codex", "exec"], "allowed_data_tiers": ["public", "private"] }
  },
  "slots": {
    "slot:coordinator": { "pool": "codex",    "model": "gpt-6.3-astra",                  "effort": "medium" },
    "slot:coder":       { "pool": "opencode", "model": "opencode-go/deepseek-v4.1-flash", "effort": "high" },
    "slot:auditor":     { "pool": "codex",    "model": "gpt-6.3-astra",                  "effort": "high" }
  }
}
```

### 配方 D：多订阅全编排（Orca + Antigravity + OpenCode + Codex）
见 [`profiles.example/models.example.json`](../profiles.example/models.example.json)：主控走 Orca / Antigravity（Gemini / Claude），编码走 OpenCode，独立审查走 Codex。

---

## 3. `profiles/<project>.json` 最少必填 4 字段

1. **`repos.<key>.local_path` 与 `default_base_branch`**：本地仓库绝对路径与默认基准分支（`main` 或 `develop`）。
2. **`release_topology.mode`**：`trunk_based` 或 `two_stage_promotion`（生产门禁 `production_gate` 代码硬锁为 `mandatory_human`）。
3. **`verification.l1_commands`**：`PreHandoffHook` 在交接前自动跑的本地单测/静态检查命令。
4. **`allowed_providers`**：允许接触该项目代码的模型供应商白名单。

## 4. 全平台排障速查（macOS / Linux / Windows）

- **Python 版本低于 3.10**：确认 `python3 --version`（Windows 下用 `py -3 --version`）为 `>= 3.10`。
- **GitHub 鉴权**：执行 `gateforge open-pr --execute` 前先运行 `gh auth login`（或设置 `GITHUB_TOKEN` / `GH_TOKEN`）。
- **随时体检**：跑 `gateforge doctor --project my-app` → `gateforge run --project my-app --goal "测试" --dry-run`。
