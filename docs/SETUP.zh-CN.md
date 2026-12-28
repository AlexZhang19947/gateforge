# GateForge 配置与接入指南

> **v3.0.0 说明**：GateForge v3.0.0 已将旧 v2 的 `run`/`drive`/`discuss`/`verify`/`open-pr` 命令替换为本地被动协调核心（[`LOCAL.md`](LOCAL.md)）与可插拔 `gateforge.agents` 层（[`ARCHITECTURE.md`](ARCHITECTURE.md)）。下文涉及旧 v2 命令的段落仅作历史参考（完整 v2 实现存档于 tag `v2-legacy-archive`）。


2 分钟把你已有的 AI 订阅和本地项目接入 GateForge（支持 macOS / Linux / Windows，零业务仓污染）。

---

**当前开发版限制**　没有独立宿主证明时不能启动真实 Go。本版在所有平台禁用
Crossproof 的 decide、verify、xray 外部执行。安装程序或传入自定义执行器均不能取得
执行资格。明确要求该验证器的流程会停止，保留原验证要求，等待隔离能力就绪。
本地结果解析和录制响应测试仍可使用。

## 1. 最快上手：复制模板发给你的智能体代配（推荐）

把下面 3 处 `<占位符>` 替换成你的实际情况，直接发给 **Antigravity、Orca、Codex、OpenCode、Claude Code、DSH 或 Pi**：

```text
请帮我安装并配置 GateForge，不要往我的业务仓库里添加任何个人配置文件：
1. 安装 GateForge v2.0.0（`pip install git+https://github.com/AlexZhang19947/gateforge.git@v2.0.0`；Python >= 3.10，零第三方运行时依赖，包含 `drive`、`status --reconcile`、`--verifier crossproof` 与外置 Profile 分层策略）。
2. 运行 `gateforge init --project <你的项目名>` 自动探测我本机已安装的智能体与 CLI。
3. 按我的实际订阅更新 `~/.config/gateforge/models.json`：
   - 我拥有的订阅/智能体：<例如：Codex + OpenCode / 仅 Claude Code / Orca + Antigravity + Codex>
   - 负责写码的模型（slot:coder）：<例如：opencode-go/deepseek-v4.1-flash 或 gpt-6.3-astra>
   - 负责独立审查的模型（slot:auditor）：<例如：gpt-6.3-astra 或 claude-opus-5-5>
4. 更新 `~/.config/gateforge/profiles/<你的项目名>.json`：
   - 本地仓库路径：<例如：/path/to/my-repo 或 C:\Users\me\code\my-repo>
   - 分支模式：<trunk_based（单主干 main）或 two_stage_promotion（develop -> main）>
   - 本地 L1 自检命令：<例如：pytest -q 或 npm test>
5. 运行 `gateforge doctor --project <你的项目名>` 和 `gateforge run --project <你的项目名> --goal "冒烟预演" --dry-run`。
6. 用通俗易懂的表格向我汇报以下透明清单：
   - **角色（`coordinator`/`coder`/`auditor`）× 智能体/池 × 模型 × 强度（`effort`）× 分配理由**；
   - 我当前的**诚实对抗多样性评级**（`cross_family` 真跨家族 vs `same_family` 单家族隔离）及含义；
   - **数据与本地足迹确认**（哪些供应商在 `allowed_providers` 内、业务仓库 0 新增文件，以及后续想换模型或调低强度时改 `models.json` 哪一行）。
```

> **全平台说明**：`~/.config/gateforge/` 在 Windows 下自动解析为 `%USERPROFILE%\.config\gateforge\`；`chmod 600` 仅在 macOS / Linux 下需要。

---

## 2. 配置完成后：用真实任务 / Issue 让智能体按 GateForge 开工

> **防跑偏提示**：建议把仓库自带的 [`skills/gateforge/SKILL.md`](../skills/gateforge/SKILL.md) 装进你的智能体（Orca / Claude Code / Codex / Antigravity / Cursor 等），以后只需说“用 GateForge 接 #42”，它就会自动遵守隔离、对抗审查与门禁流程。

遇到真实任务时，替换 `<占位符>` 直接发给你的智能体：

### A. 接手真实 GitHub Issue 或明确需求
```text
请用 GateForge 推进项目 `<你的项目名>` 的 Issue #<编号>（<一句话目标>）：
1. 先执行 `gateforge run --project <你的项目名> --repo <仓库键名> --gh-issue <编号> --goal "<目标>" --dry-run`，把判定的轨道、PR 目标分支（`target_base_branch`）、Issue 认领防撞车状态、模型槽位和锁检查结果发给我看。
2. 等我确认后再加 `--execute` 在隔离 worktree 中正式执行（带上 `--gh-issue <编号>` 会在开工时自动认领 GitHub Assignee 并发送幂等认领评论）。
3. 编码完成后跑 `gateforge verify <run_id> --ci-exit-code <N> [--verifier none|auto|crossproof]`（纯证据独立审查）和 `gateforge open-pr <run_id> --execute`（默认 `--dry-run`，`--execute` 取 profile 里的 `default_base_branch` 或 `--base-branch <分支>`），或用 `gateforge drive <run_id> --until pr` 连续推进（注意：`--until done` 停在 `GATE_DONE` 等待人工显式确认），把 PR 链接和审查裁决汇报给我（先不要合并）。
```

### B. 模糊想法 / 架构方案先起草（Stage 0）
```text
先不要写代码，请用 `gateforge discuss --topic "<想法或技术方案>" --write-rfc [--verifier none|auto|crossproof]` 起草方案，并列出约束和需要我决定的事项。
列出草稿和约束，我拍板后再用 `gateforge promote <rfc_id> --approve-draft --project <你的项目名> --repo <repo-id>` 转成正式任务契约。
```

### C. 孤儿对账、崩溃续跑与人工门禁交接
- **纯只读孤儿对账**：*“执行 `gateforge status --reconcile`，检查 PID、worktree 与 WAL 状态（不改 `state.db`、不删 worktree）。”*
- **断网/重启恢复**：*“执行 `gateforge resume <run_id>` 对账 WAL 状态并续跑。”*
- **人工接管、交还与终审关单**：控制面状态机提供 `takeover`、`handback` 与 `confirm_done` 原语，保持 `owner_epoch` 栅栏并将 `GATE_DONE -> CLOSED` 严格锁定为人工确认（`drive --until done` 到达 `GATE_DONE` 后自动停在 `WAITING_HUMAN`）。

---

## 3. 常见订阅 `models.json` 抄作业模板（手动微调参考）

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
    "opencode": { "engine": "cli", "provider": "opencode", "family": "deepseek", "command": ["opencode", "run", "--standalone", "--format", "json"], "allowed_data_tiers": ["public", "private"] },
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

## 4. `profiles/<project>.json` 最少必填 4 字段

1. **`repos.<key>.local_path` 与 `default_base_branch`**：本地仓库绝对路径与默认基准分支（`main` 或 `develop`）。
2. **`release_topology.mode`**：`trunk_based` 或 `two_stage_promotion`（生产门禁 `production_gate` 代码硬锁为 `mandatory_human`）。
3. **`verification.l1_commands`**：`PreHandoffHook` 在交接前自动跑的本地单测/静态检查命令。
4. **`allowed_providers`**：允许接触该项目代码的模型供应商白名单。

## 5. 透明声明、隐私边界与红线

- **分配理由全透明（`gateforge init`）**：每次初始化都会输出 `assignment_explanation`，讲清楚探测到/未探测到哪些工具、每个角色为何分配该模型与强度、当前属于 `cross_family` 还是 `same_family` 评级，以及如何修改 `~/.config/gateforge/models.json`。
- **数据流向与零遥测**：GateForge **自身零遥测、不向任何第三方上传数据**；只有 `allowed_providers` 白名单里的模型供应商会接触项目上下文；所有落盘 CAS 日志与轨迹均强制经过 `Redactor` 脱敏。
- **零惊喜本地足迹与干净卸载**：
  - 仅在 `~/.config/gateforge/`（配置）与 `~/.local/state/gateforge/`（SQLite WAL 与隔离 worktree）写入，**业务仓库 0 新增文件**；
  - 随时干净卸载：`pip uninstall gateforge` 并删除上述两个目录即可。
- **额度与人工门禁预告**：`--dry-run` 在真正调用模型或写入 GitHub 前，先展示轨道、模型槽位、高危升轨条件与必须人工拍板的节点。
- **GateForge 绝不做的 4 件事**：绝不托管或上传你的 API Key；绝不绕过 GitHub 分支保护；绝不自动部署生产（硬锁 `mandatory_human`）；绝不在无加固 `--network=none` 容器时自动执行不可信反例代码。

## 6. 全平台排障速查（macOS / Linux / Windows）

- **Python 版本低于 3.10**：确认 `python3 --version`（Windows 下用 `py -3 --version`）为 `>= 3.10`。
- **GitHub 鉴权**：执行 `gateforge open-pr --execute` 前先运行 `gh auth login`（或设置 `GITHUB_TOKEN` / `GH_TOKEN`）。
- **随时体检**：跑 `gateforge doctor --project my-app` → `gateforge run --project my-app --goal "测试" --dry-run`。

### 执行证据与兼容性

执行器由供应商和显式指定的适配器共同确定。资源池改名不会改变执行器。OpenCode 需要带渠道的模型名与匹配的推理档位，使用独立服务模式。OpenCode 只读任务要求下文的独立 Go 环境。使用业务数据前需在实际平台完成验证。

OpenCode 的每个可见步骤必须与同一会话中的原生响应消息顺序、编号和身份一致。分页不完整、未知步骤、重试、辅助模型事件或身份冲突会阻止交接。记录只证明已观察的步骤，供应商版本与账单仍可为未知。失败时保留原工作树和回执。历史运行缺少候选证据时需人工核对。

通过 Python 接口人工覆盖审查时，调用方须核实批准人，显式提供授权、当前候选编号、裁决人、理由及授权引用，系统单独记录人工来源。创建 PR 要求当前候选审查通过、分支及证据一致。预览成功不能证明已具备执行条件。

### 恢复交付中的模型调用

先用 `gateforge resume <run_id>` 查看原调用，用 `status --reconcile` 只读核对运行状态。两者均不启动推理，外部写入的核对结果也不能授权重发模型请求。

- `PREPARED` 表示记录了意图，原任务仍有一次派发机会。处于 `DISPATCHED`、`UNKNOWN`、本地检查中断或控制权已改变时，保留状态目录及工作树，等待人工核对。不要新建任务试探。
- 已取得实现结果时，使用原配置执行 `gateforge drive <run_id> --until implement`。若 Git 提交已启动，恢复时核对父提交、目录树和调用编号。提交或测试状态未知时，不重复执行。原工作树丢失、策略变化、锁失效或检查失败均停止推进。
- 已保存审查结果时，使用原验证命令和重新观察的 CI 证据。同一候选及路由可复用原审查结果，后续验证仍需通过。
- 防重复范围为同一状态目录、同一交付任务。不同任务编号、供应商内部重试及无关客户端不在此保证内。

升级前暂停写入并保留完整状态目录。首次可写打开含任务的版本零数据库，会在同目录创建经完整性检查的私有备份 `*.pre-invocations-*`。只读预览不会升级。旧库中尚未结束的 IMPLEMENT 与 VERIFY 运行即使没有回执也需要人工核对。未完成调用在外部操作日志中留下上一版可识别的人工阻断标记。禁止新旧版本混用。有未决操作或升级后已发生外部影响时保留现场。仅在确认没有这些影响时，将升级前备份恢复到独立目录，核对任务和回执后再切换。

### OpenCode Go 独立运行环境

**当前版本阻断真实 Go 动态操作。** 尚无经独立核实的宿主登记和隔离服务。元数据预检、
探测及 Go 交付会在打开原生库和启动进程前返回 `GO_HOST_CUSTODY_UNAVAILABLE`
或更早的范围错误。空状态目录、重新登录和账单文件都不能证明隔离有效。命令行参数、
环境变量与模拟签发者均不能开启真实调用。其他适配器沿用原有规则。

以下配置仅供理解离线协议和旧版证据。不要为了处理未决任务重新准备凭据。

在仓外 models.json 的 Go 池或编码、审查角色上增加以下配置。模型名需带渠道并显式指定档位。池与角色要求必须一致，禁止配置备用池。

```json
{
  "subscription_policy": {
    "runtime_id": "editor",
    "account_ref": "<OAuth 连接标识的 SHA-256>",
    "workspace_ref": "<工作区标识的 SHA-256>",
    "max_in_flight": 1,
    "min_remaining_pct": 5
  }
}
```

Go 会话在提交提示前固定使用 `--title GateForge`，避免触发自动标题生成。OpenCode 2.6.7
在模型请求钩子之后才使用标题钩子的返回值。若仍收到标题请求，运行时会阻断派发，成功保存
私有标记时显示 `TITLE_REQUEST_DENIED`。这个错误码无法判断较早的主请求是否已到达供应商，
未知尝试仍须保留并人工核对。

旧版证据可包含独立私有目录（0700）、独立模式 OpenCode 2.6.7 数据库和 billing.json（0600）。
保留原有凭据隔离，禁止复制个人登录库。沙箱、激活后的插件目录、档位及额度校验均通过
离线测试验证。历史限费凭据的字段如下。

- project_id、account_ref、workspace_ref 绑定项目、账户及订阅工作区。
- binary_sha256 绑定已核实的 OpenCode 可执行文件内容。
- checked_at 和 expires_at 使用 Unix 整数秒，有效期最多 24 小时。
- use_balance、allow_paid_fallback、auto_purchase 均须为布尔值 false。此记录仅代表人工核对，实际账单另行确认。

普通 doctor 做静态检查。`--runtime` 和 `--probe` 均不授予执行资格。遇到未决结果时，
不得更换编号或状态根重试。

首次执行与返工使用相同的私有检查环境。macOS 另限制项目只读并禁止检查进程联网。其他平台请在独立隔离环境中运行可信命令。旧版讨论接口中的 Crossproof decide 需要额外提供 `--external-authorization` 授权引用，明确允许单独核算的外部调用。RFC 记录授权摘要，不能将其费用并入 Go 订阅。需要零外部推理时禁用该验证器。

## 单次任务用量核对

用原任务的全局 `--state-root` 运行 `gateforge usage RUN_ID`。命令只读本地数据库快照，
不迁移旧库、不访问账户、不重放请求。每个调用尝试只计一次，准备阶段不计入派发。
已派发也可能未到达服务端。结果未知时应核查原调用。报告仅覆盖台账中的交付调用和探测，
不涵盖其他工具的独立调用或供应商全部历史。

OpenCode 默认按步骤累加。标注 `usage_kind: "cumulative"` 的累计序列只取单调不减的末值。
重复完成事件只计一次，冲突、重置、混合口径或缺失字段保留未知。执行身份仍严格校验完整顺序。
其他适配器可提供末次快照。耗时 `wall_ms` 包括派发至首次结果落盘之间的本地工作。
未知派发的固定错误码标明上下文、主请求、HTTP 钩子或进程退出证据的缺口。
缺少标记不能证明供应商没有收到请求。旧记录可能缺少诊断信息。
输出省略原始会话、账户、路径、提示和响应，模型和调用用摘要标识。
`observed` 按字段汇总，只要有一个已派发尝试缺少该字段，汇总值就为 null。
请结合尝试状态和可见事件判断覆盖范围。

可选用 `gateforge usage RUN_ID --rates rates.json --billing receipts.json`，格式和示例见
[英文说明](SETUP.md#accounting-for-one-run)。两个文件只在本地使用，与 Go 限费证明分开存放。
标准价按精确模型和档位匹配，单价以每百万单位的美元增量表示，缓存和推理已包含的部分应扣除。
身份、价格、五项计数或主调用范围不完整时不估算。供应商报告金额、标准价估算、套餐消耗、
新增实付分别列示。后两项只接受操作者确认的独立凭据，缺项请省略。系统校验引用、归属和文件内
重复项，凭据真实性由操作者核验。额度百分比不变也不能证明零消耗。

报价与账单文件必须由当前用户持有，父目录须由本人控制，禁止组或其他用户写入。
仅接受稳定、无链接、不超过 1 MiB 的普通文件，拒绝重复键、额外字段。公开报价用 0644
或更严格的权限，私有账单用 0600 或更严格的权限。无法验证所有权时停止导入。
普通任务的人工确认账单可以显示 `observed.incremental_cash_usd = "0"`。
同一条金额用于探测时，只显示在 `attempts[].unverified_operator_amounts.incremental_cash_usd`，
汇总的实付仍为 null，不能以此认定付款结果。

[离线验收索引](acceptance.json)列出 100 项与测试方法的对应关系。运行
`python -m unittest discover -s tests -v` 并核对平台跳过项。
真实运行时、单次探测、项目执行和业务验收分别保留证据与授权。

## 离线核查和启动前保护

使用 `gateforge --state-root STATE invocation inspect ATTEMPT`，传入 v1 尝试编号或
`usage` 输出的 attempt_ref 摘要。若已有获准使用、确认静止的单会话 OpenCode 2.6.7
证据，可加 `--native-snapshot FILE`。不要为取证启动客户端、复制登录库或强制合并 WAL。
命令不访问凭据和消息正文，不联网、不迁移、不释放占用、不重放。命令行不提供真实裁决写入或升级入口。

输出中的 ok 只代表读取完成。台账检查核对本地请求指纹、控制权版本、事件和人工阻断记录。
旧 probe.claim 仅作来源提示。原生会话即使模型和档位相符，关联仍显示未验证。
认领、唤醒、队列、任务和自动化记录都可能表示恢复风险。没有发现这些标记也不会解除阻断。
进程是否终止、供应商是否接收、现金费用及放行资格均不能由本地快照单独证明。

核查只支持本机 POSIX 静态 SQLite 证据，需本人所有、可信父目录、无路径别名，原生文件
权限为 0600。核对文件前后状态、保留锁及表列白名单。存在未合并的非空 WAL 或回滚日志、
文件变化、版本不支持或权限不足时停止。静态检查不能证明外部执行者始终不存在。

绑定 Go 在启动元数据进程前先查原台账和冻结范围，派发期间复查，并拦截原生恢复风险。
未受管的普通 OpenCode 不再继承宿主的个人库、服务或 HOME，缺少隔离时报
`OPENCODE_ISOLATION_REQUIRED`。传入 runner 不能取得真实启动权。其他引擎保持原选择方式。
必须沿用原授权状态根和配置根。本阶段不实现可信宿主登记、跨根防回退、原生恢复处置、
已启动进程的即时撤权或任何生产性解除阻断能力。

状态查询范围包含探测时，整份结果使用静态脱敏视图，普通任务显示 STATIC_ONLY。
查询不会检查工作树或调用外部服务。可按无关项目筛选后查看该项目原有状态。
存在未决受保护调用时，同一状态根中无法证明隔离的交付回调和外部验证也会被拦截。
本版拒绝启动外部 Crossproof，返回 `CROSSPROOF_ISOLATION_REQUIRED`。
仅提供独立主目录无法证明文件隔离。

查询全部项目时省略 `--project`，空项目名会被拒绝。新建状态目录使用私有权限，
已有目录若可被同组写入，需要所有者核查，程序不会自动改权限。普通业务的跨平台读取
不授权核查受保护快照。备用池不可用时，保留原槽位和切换次数，阻断任务等待人工核对。

零写入保证适用于离线核查。实时启动检查读取当前台账，SQLite 可能更新共享内存文件。
历史记录矛盾或缺少额度占用证据时，无法证明独立的其他范围也会被阻断。
不要通过重置状态或重发旧请求消除阻断。

### 预览历史裁决

在获准使用的静态 v1 快照上运行 `gateforge --state-root STATE invocation resolve ATTEMPT`。
尝试编号和可选的 `--native-snapshot FILE` 与离线核查相同。预览仅支持记录一致、
仍为 UNKNOWN 且只有一次调用的 Go High 合成探测。可用 `--decision` 比对
`CONFIRMED_NOT_SENT`（确认未发送）、`CONFIRMED_TERMINAL`（确认已终结）或
`TERMINAL_UNATTRIBUTED`（已终结但请求归属仍不明）。预览成功后返回目标摘要
`target_ref`、审阅摘要和证据缺口。即使完全匹配也保持 `STILL_UNRESOLVED`。
传入生效或批准参数时，命令在打开输入前拒绝。

可选的 `--evidence FILE` 只接受权限 0600、不超过 16 KiB 的私有普通文件。
使用 UTF-8 JSON，schema 为 `probe-evidence.v1`，target 取同一范围预览返回的
`target_ref`。来源、会话、原生环境、供应商、传输、隔离和进程证据分别使用
64 位小写十六进制摘要。覆盖窗口用 Unix 毫秒，观测和过期时间用 Unix 秒，
隔离代次为正整数。字段和枚举见[校验器](../src/gateforge/core/resolution.py)，
格式示例见[合成测试](../tests/resolution_fixtures.py)。不要传入凭据、自由文本或证据正文。
文件本身不能证明来源可信或确认实付金额。

显式 v1 到 v2 迁移、独立取证签发（最长 5 分钟）、历史批准（最长 15 分钟）、
归属不明时的单独风险确认，只在测试自行创建的临时库中演练。封存后保留原始 UNKNOWN
和人工阻断记录。确认响应丢失时只能按同一操作补记，撤销或冲突后持续阻断。
此版本未安装生产签发、防回退见证或隔离服务，不释放容量。

### 历史占用和离线容量测试

静止测试库上的 `invocation inspect`、`status --reconcile`、`resume` 和 `usage`
保留原始 UNKNOWN，另列 SEALED 封存及审计状态。静态报告不能核实现场保证，封存记录
不进入可恢复队列，驱动预览返回空计划。不得删除人工阻断记录。待确认、冲突和撤销均保留占用。

内部演练仅使用专门创建的临时库。新的单次批准与零新增实付证明需配对，签发时间必须晚于封存。
同工作区跨项目计算容量，同一原生库互斥。固定模拟请求只产生一份回执。若测试进程退出后
SQLite 仍有未合并日志，静态查询会停止。专用恢复入口只能在原临时库中核对同一待确认操作，
不会恢复请求，也不接受生产数据库路径。

演练使用独立留存的同期证据复算原始运行身份。`c8dd102` 以运行绑定生成任务编号，
`769f517` 用授予记录生成编号，并在运行绑定中加入固定标题。`tests/fixtures`
中的两份插件快照取自相应提交，仅作文本输入。缺少历史材料或会话归属不明确时保留占用。
只有一个候选请求匹配时，仍须独立核实结果及证据覆盖范围。

仅 v1 接受显式原生快照核查。v2 测试库拒绝任意原生路径，包括从同一库的其他任务传入。
`SEALED_NATIVE` 封存后，演练只接受同一保管者提供的有效脱敏视图。见证方记录已见
时间上界，紧急撤销也不能降低该值。全部审批与限费编号共用一个防重复登记范围。

`HTTP_READY` 仅表示已准备传输。只有独立见证确认控制器已停止且未交接，才能记录
`NOT_HANDED_OFF`。交接不明或回执缺失时按 `UNKNOWN` 保留占用。见证方失联时，
本地负面记录保持待确认。禁止通过重发请求或清除未匹配的预留来恢复审计。

更换凭据时，每次交接均需独立确认新旧凭据对应同一供应商主体和工作区。脱敏视图只在
原签发时间区间内有效，当前不支持续期，过期后阻断。即使确认响应丢失后补齐了审计，
传输结果仍记作 `transport_outcome=UNKNOWN`。只有未中断的原执行流程取得可信回执
才能记录已验证的结果。

## 开发版原分工与兼容性

新建配置可用 `gateforge init --original-route --project demo`。三个客户端都可见时也推荐该分工。已有配置仍保留。协调由当前主会话承担，不自动增加一次模型调用。模板只包含渠道、模型与权限意图，未绑定真实账户。

- `doctor --project demo` 返回六种等级与风险组合。`run --dry-run` 的 `delivery_readiness` 区分静态阻断与尚未验证。两者都不授权真实调用。已知 npm 版 Codex 0.180.0 的完成事件缺少模型字段，无法作为可信独审结果。
- `discuss` 生成的本地骨架默认是草稿。明确确认后可用 `promote <rfc_id> --approve-draft --project demo --repo <repo-id>` 输出任务合同。将单个合同或仅含一项的数组传给 `run --project demo --repo <repo-key> --contract <file> --dry-run`。仓库标识和配置中的仓库键分别使用。不能同时传入目标或覆盖风险、等级和任务类型。合同不授予执行、付费和发布权限。
- 命中项目要求的 Crossproof 默认不可降级。只有项目所有者明确将策略定义为偏好时才使用 `required: false`。外部运行仍关闭。审查结果必须为唯一的 findings JSON 对象，禁止携带裁决字段。verify 的 passed 表示实际裁决通过。人工录入的发现不能替代发布证据。
- 受管 Go 必须能观察到适用于当前成员、覆盖全部消费且未过期的零美元预算。实施或审查还需明确的 `max_model_requests` 整数（1 到 128）。这些校验不能证明最终实付、启动权限或历史占用已解除。现有保护仍有效，勿修改旧授权或通过重新登录、换目录规避。
- 合并读取器必须返回原审批提交、目标提交、必需检查清单及来源和成功结果。部署证据应绑定实际合并版本及业务验证。命令行缺少对应受信回调时停止并交接，不会自动完成远端发布。
