# Rill

[English](README.md) | **简体中文**

**Rill** 是一个低侵入、高自主性的 Agent 运行时，核心围绕**稳定的用户目标、自由的探索方式、诚实的成本核算与可选领域能力包**（含防御性安全审计）构建。

Rill 原生支持 **Windows（PowerShell / Git Bash）**、**Linux**、**macOS** 以及 **Docker 沙箱**（支持可选的 `--airgap` 断网隔离），同时提供完整的命令行工具（`rill`）与可选的本地 Web 工作台（`rill ui`），支持实时多轮对话、任务监控与探索双图回放。

> **执行与安全提示**
> 在 `--sandbox local` 模式下，Rill 会以当前用户权限直接在你的本机执行 Shell 命令。若审计不可信代码仓或执行长程任务，建议使用 `--sandbox docker`（可配合 `--airgap`）。Rill 的安全能力包严格限定为防御性用途（源码定位、根因分析与补丁修复，不生成攻击利用载荷）。

---

## 工作原理

Rill 保持内核轻量，向模型提供真实、可靠的执行原语，而不是用死板脚本替模型做决定：

- **低侵入核心循环**：基于 ReAct 循环，提供 Shell 执行、工作区文件操作、上下文裁剪与结构化工具元数据；核心运行时仅依赖 `requests` 与 `anthropic`。
- **版本化用户目标（`goal.json`）**：权威目标归用户所有。Agent 可提出目标修订建议（`proposed_revision`），但仅在用户明确批准后生效，防止任务跑偏。
- **自组织多 Agent 团队（`--team-tool`）**：面对复杂任务时，Agent 可自主派生、通信、等待和停止专业协作者，所有成员共享统一预算与安全护栏，用户也可随时实时纠偏。
- **长程多波次任务（`rill campaign`）**：支持断点续跑（`--resume`）、独立输出目录、停滞看门狗（Watchdog）与有界收尾（Settlement），避免长任务无限空转。
- **可修正探索记忆（`rill memory`）**：记录带作用域的事实与结论，支持基于 SHA-256 的文件新鲜度校验；当当前代码证据推翻历史经验时，可通过 `supersede` 显式替代旧记忆。
- **诚实的四态成本核算**：模型定价明确区分为 `complete`（完整）、`free`（免费）、`partial`（部分）与 `unknown`（未知），绝不将未定价 Token 静默按 \$0 计费。
- **严格三层架构**：核心内核、反馈策略与可选领域包解耦隔离，并通过 AST 架构边界测试强制验证（`tests/test_architecture.py`）。

```mermaid
flowchart TB
    User["用户意图与授权<br/>rill config · TrustStore · goal.json"] --> Agent["自主决策循环<br/>Rill ReAct 引擎 · 自定义模型 · 四态验证器"]
    Pack["可选领域包 (L3)<br/>rill.packs.security（攻击面映射 · 工具 · Playbook）"] -.按 profile 加载.-> Caps
    Agent <--> Caps["通用能力层<br/>原生 team · bash + ToolRegistry · 可修正记忆 · 上下文裁剪"]
    Caps <--> Kernel["Rill 内核 (L1)<br/>BudgetLedger · 版本化目标门禁 · 有界收尾 · 三态结果 · Docker/Shell"]
```

---

## 环境要求

- **Python** `3.10+`
- **Git**（推荐，用于工作区检查与补丁生成）
- **Docker**（可选，仅使用 `--sandbox docker` / `--airgap` 时需要）
- **Node.js 18+**（可选，仅在二次开发 `web/` 前端时需要；Python 包已内置编译好的前端静态资源）

---

## 安装

推荐从源码安装：

```bash
git clone https://github.com/zel0wisp/rill.git
cd rill

# 仅安装核心 CLI
pip install -e .

# 安装核心 CLI + 本地 Workbench Web 工作台（FastAPI + Uvicorn + 内置 React 前端）
pip install -e ".[ui]"

# 安装开发与测试依赖
pip install -e ".[dev,ui]"
```

> Python 发行包名称为 **`rill-agent`**（安装后提供 `rill` 命令行入口与 `import rill` Python 模块）。

### 可选：构建 Docker 沙箱镜像

```bash
docker build -t rill-sandbox:latest .
```

---

## 快速开始

### 1. 初始化配置并检查环境

```bash
rill config init
rill doctor
```

`rill doctor` 会检查 Python、Shell、Git、Docker 镜像就绪状态、已配置模型、工作区信任状态以及 `[ui]` 可选依赖是否就绪。

### 2. 配置模型

Rill 内置了四个常用预设，默认读取对应环境变量：

| 别名 | 默认模型 ID | 协议 | API Key 环境变量 |
| :--- | :--- | :--- | :--- |
| `deepseek` | `deepseek-v4-flash` | `openai-chat` | `DEEPSEEK_API_KEY` |
| `glm` | `glm-5.3-flash` | `openai-chat` | `ZHIPU_API_KEY` |
| `openai` | `gpt-6-sol` | `openai-responses` | `OPENAI_API_KEY` |
| `anthropic` | `claude-sonnet-4-6` | `anthropic` | `ANTHROPIC_API_KEY` |

你也可以自由添加任意 **OpenAI 兼容**（`openai-chat`、`openai-responses`）或 **Anthropic 兼容**（`anthropic`）接口——包括通义千问、Kimi、OpenRouter、私有网关或本地 Ollama / vLLM：

```bash
# 示例：添加云端 OpenAI 兼容模型（推荐通过环境变量引用 API Key）
rill models add qwen-coder \
  --model qwen3-coder-plus \
  --api-base https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --api-key-env DASHSCOPE_API_KEY \
  --input-price 0.50 --output-price 1.50 \
  --set-default

# 示例：添加本地无密钥 Ollama 模型，显式声明免费（$0/token, cost_known=true）
rill models add ollama-local \
  --model qwen2.5-coder:32b \
  --api-base http://127.0.0.1:11434/v1 \
  --free \
  --max-concurrency 1

# 查看模型列表并测试连通性
rill models list
rill models test qwen-coder
```

> 你也可以直接在 Web 工作台的 **设置 → 模型配置** 中新增、编辑、重命名模型，从 `/v1/models` 自动拉取模型列表，并一键测速。

### 3. 启动本地 Web 工作台（`rill ui`）

需先安装可选依赖 `[ui]`（`pip install -e ".[ui]"`）：

```bash
rill ui --host 127.0.0.1 --port 8787
```

在浏览器打开 `http://127.0.0.1:8787` 即可直接与 Rill 对话。

若需监听非回环地址（如 `0.0.0.0`），Rill 会强制要求配置鉴权令牌：

```bash
rill ui --host 0.0.0.0 --port 8787 --token "your-secret-token"
# 或提前设置环境变量 RILL_UI_TOKEN
```

### 4. 通过 CLI 运行任务

```bash
# 通用任务（轻量 objective 配置，最低额外 Token 开销）
rill run \
  --workdir ./my-project \
  --profile objective \
  --goal-tool \
  --settlement \
  --task "分析 data.csv 并将结果写入 summary.json。"

# 防御性安全审计（Docker 沙箱 + 自组织团队）
rill run \
  --workdir ./target-repo \
  --mode audit \
  --profile security \
  --sandbox docker \
  --docker-image rill-sandbox:latest \
  --team-tool \
  --goal-tool \
  --settlement \
  --max-turns 120 \
  --max-wall-s 2700 \
  --max-total-cost 1.00 \
  --task "执行防御性安全审计，输出 AUDIT_REPORT.json 和 patches/*.diff。"

# 长程多波次审计（含看门狗与断点续跑）
rill campaign \
  --workdir ./large-workspace \
  --out-dir runs/audit_campaign \
  --profile security \
  --max-total-wall-s 10800 \
  --max-total-cost 2.50 \
  --task "对代码仓开展全面防御性安全审计。"

# 从中断检查点继续运行
rill campaign \
  --workdir ./large-workspace \
  --out-dir runs/audit_campaign \
  --resume \
  --task "继续完成防御性安全审计。"
```

---

## Web 工作台（`rill ui`）

### 选择聊天或自动化任务

**新聊天**会处理当前请求，按需调用工具。回复后进入「等待消息」状态，下一条消息沿用会话历史。执行器暂时无法接收消息时，输入框会保留草稿。

**新建自动化任务**会创建独立的后台任务。启动前请确认工作区、模型、沙箱、时长、周期数和美元预算。点击「转为自动化任务」会带入当前目标和已记录的全部用户补充。请删除过时要求，按需填写约束、决策、已有成果、待解决问题和交付物，再确认启动。最近一次模型回复仅供对照，不会自动写入任务。原聊天仍可继续使用。

在**任务中心**查看进度、暂停、继续或停止。可以组合多项检查，包括文件最小字节数、有效 JSON、顶层必填字段、指定数组或根数组的最低条数，以及 JUnit XML 测试报告。报告必须包含指定用例，且无失败、错误或跳过。系统只读取报告，无法确认报告是否最新，也不会自行执行测试。任一检查未通过，任务会在授权上限内继续尝试。默认保留人工签收，签收时按当前目标重新检查文件。内容质量仍需自行核对。

例如，自动化任务可以通过 `delivery_checks` 要求报告至少有 100 条记录且需人工签收。请勿与旧版 `acceptance`、`deliverable` 参数混用。

```json
[
  {"kind": "json_schema", "path": "report.json", "required_keys": ["source"], "nonempty_list_keys": ["rows"], "min_items": 100},
  {"kind": "human_review"}
]
```

审批目标修改时需提供提案编号。先用 `rill tasks goal TASK_ID` 查看提案，再运行 `rill tasks goal TASK_ID --approve --proposal-id ID` 或改用 `--reject`。HTTP 客户端须将目标接口返回的 `goal.proposed_revision.proposal_id` 作为 `proposal_id` 发给审批接口。收到 HTTP 409 时，请刷新并重新核对提案。

关闭网页或退出 Web 服务后，独立进程仍可继续工作。重新启动 `rill ui` 或运行 `rill tasks recover` 可重新派发排队中的任务。意外中断的任务会标记为暂停，恢复前请先核对工作区是否已有未完成的修改。恢复时沿用已完成周期的检查点和原授权上限。额度耗尽后请新建任务并重新确认预算。安装包不会注册开机自启服务。

```bash
rill tasks list
rill tasks pause <task_id>
rill tasks resume <task_id>
rill tasks stop <task_id>
```

HTTP 客户端可使用 `interaction_mode=chat` 搭配 `kind=run`，或使用 `interaction_mode=autonomous` 搭配 `kind=campaign`。省略交互模式时保留原执行方式。任务控制接口为 `/api/v1/tasks/{task_id}/` 下的 `pause`、`resume`、`accept` 和 `stop`，均使用 POST。

- **目标修订内联审批**：当 Agent 提议修改目标时，主会话会弹出审批横幅，支持附带备注一键批准或拒绝。
- **分组执行进度与用量浮窗**：自动折叠展示工具调用和中间进展，实时查看 Token、费用、轮次与预算消耗比例。
- **探索 × 代码资产双图**：支持拖拽缩放的双层关系图，将探索节点（事实、假设、发现、修订）关联到源码资产，内置 SHA-256 新鲜度提示、事件序号（`seq`）时间轴回放及受限只读源码预览。
- **活动记录、团队协作、文件产物与原始事件流**：支持按时间线审计操作、向团队成员发送实时纠偏指令、安全预览工作区与会话产物、导出完整 JSONL 事件流。
- **设置与环境诊断**：可视化管理自定义模型（新增、编辑、重命名、删除、恢复内置、拉取目录、连通性测速）、切换深色 / 浅色 / 跟随系统主题与配色、查看 `rill doctor` 诊断结果、授权或撤销工作区信任。

### 主会话斜杠指令

在工作台主会话输入框中键入 `/` 即可调用快捷指令：

| 指令 | 功能 |
| :--- | :--- |
| `/goal <新目标>` | 修订权威任务目标并递增版本号 |
| `/steer <成员> <指令>` | 向指定团队成员发送实时纠偏指令 |
| `/graph` | 切换到「探索 × 资产双图」标签页 |
| `/files` | 打开右侧工作区产物与文件预览面板 |
| `/stop` | 向运行中的任务发送优雅停止信号 |
| `/export` | 导出当前任务快照与事件流 JSON |

---

## CLI 命令速查

| 命令 | 说明 |
| :--- | :--- |
| `rill run --task "..." [选项]` | 运行单会话 Agent 任务（`--workdir`、`--profile`、`--mode`、`--provider`、`--model`、`--sandbox`、`--airgap`、`--goal-tool`、`--team-tool`、`--settlement`、`--max-turns`、`--max-wall-s`、`--max-total-cost`、`--memory-file`） |
| `rill campaign --task "..." [选项]` | 运行长程多波次任务，带看门狗与断点续跑（`--out-dir`、`--resume`、`--max-waves`、`--wave-max-wall-s`、`--wave-max-turns`、`--max-total-wall-s`、`--max-total-cost`、`--stall-timeout-s`） |
| `rill tasks list \| show \| events \| graph \| goal \| steer \| stop` | 查看任务列表与快照、读取结构化事件流（`--since`、`--type`、`--sse`）、导出双图 JSON、审批/修订目标、实时纠偏团队或跨进程停止任务 |
| `rill models list \| show \| add \| remove \| default \| test` | 管理内置与自定义 OpenAI/Anthropic 兼容模型、切换默认模型并测试连通性 |
| `rill config init \| show \| set \| trust \| untrust` | 初始化 `~/.rill/`、查看各配置项生效来源、修改全局默认值以及管理工作区信任 |
| `rill skills list \| show \| enable \| disable \| install \| remove` | 发现、查看、启停与安装 `SKILL.md` 技能（工作区技能需先授权 `trust --scope skills`；`--source` 用于选择同名冲突来源，`--global` 作用于全部工作区） |
| `rill plugins list \| show \| enable \| disable \| install \| remove` | 管理声明式插件包（`plugin.json` 打包 `skills`、`rules` 与 `mcp_servers` 声明；工作区插件需先授权 `trust --scope plugins`；同名冲突保留全部来源记录） |
| `rill memory [--file PATH] query \| list \| show \| record \| supersede \| evidence \| freshness \| export-graph` | 查询、记录、替代、校验 SHA-256 新鲜度并导出可修正探索记忆（`$RILL_MEMORY_FILE`） |
| `rill report <summary_path> [校验项]` | 离线只读三态结果核验，不启动 Agent 也不访问网络（`--workspace`、`--require-file`、`--require-json`、`--sha256`、`--journal`、`--metrics`） |
| `rill doctor [--workspace PATH] [--json]` | 诊断 Python、Shell、Git、Docker、模型就绪度、工作区信任提示与可选扩展 |
| `rill ui [--host] [--port] [--token]` | 启动本地 Rill Workbench HTTP/SSE 服务与 Web 界面（需安装 `[ui]`） |

对任意子命令执行 `rill <子命令> --help` 可查看全部参数说明。

---

## 配置模式、优先级与工作区信任

### 配置模式（`--profile`）

| 模式 | 行为说明 | 适用场景 |
| :--- | :--- | :--- |
| `neutral` | 纯净 L1 内核，零策略干预、不加载领域包 | 极简基线与低提示词干扰任务 |
| `objective` | L1 内核 + 仅提供客观停滞事实 | 常规编码、分析任务，Token 开销最低 |
| `security` | L1 内核 + L3 安全能力包 + 经验证的 L2 反馈策略 | 防御性安全审计与漏洞定位 |

### 配置优先级

Rill 按以下明确顺序解析配置（优先级从高到低），并可通过 `rill config show` 查看每一项的实际来源：

1. **环境变量**（`RILL_PROFILE`、`RILL_MODE`、`RILL_MODEL`、`RILL_EFFORT`、`RILL_SANDBOX`、`RILL_DOCKER_IMAGE`、`RILL_AIRGAP`、`RILL_MAX_TURNS`、`RILL_MAX_TOTAL_COST`）
2. **工作区配置**（`<workspace>/.rill/config.json`）——敏感配置项需经用户显式信任
3. **用户全局配置**（`~/.rill/config.json` 或 `$RILL_HOME/config.json`）
4. **内置默认值**

### 工作区信任门禁

打开或审计未知仓库时，Rill **绝不会**静默放宽沙箱限制、关闭 `--airgap` 或劫持模型接口地址。仓库内 `<workspace>/.rill/` 中的敏感配置和工作区声明模型默认会被忽略，直到你显式授权：

```bash
# 信任已审查的工作区
rill config trust --workspace ./my-repo --scope config --scope models

# 新增授权会保留已有范围
rill config trust --workspace ./my-repo --scope skills

# 按范围撤销，或一次性撤销全部信任
rill config untrust --workspace ./my-repo --scope skills
rill config untrust --workspace ./my-repo
```

信任记录保存在本机 `~/.rill/trust.json`；通过 `--api-key` 传入的密钥仅保存在 `~/.rill/credentials.json`（POSIX 下权限为 `0600`），绝不写入目标代码仓。

### Skills 与声明式插件（v1）

- **来源优先级**：用户全局 Skill 始终优先于同名工作区 Skill（即使工作区已信任），工作区优先于插件；被遮蔽的版本仍作为冲突记录保留，CLI/Workbench 同时展示实际生效版本。
- **显式信任**：Workbench 扩展页面只授权用户明确勾选的 `skills`/`plugins` 范围，绝不隐式授予 `config`、`models`、`mcp`；授权是增量的，可按范围撤销。
- **安全安装**：同名安装默认返回 409 冲突，必须由用户确认替换；先在临时目录完成复制与 SHA-256 完整性校验，再原子替换，失败保留原版本。
- **启停作用域**：启停状态按工作区、来源与所属插件区分；兼容旧 `extensions.json` 名称列表并平滑迁移，一个工作区的操作不会影响其他工作区或全局来源。
- **技能检索**：模型可通过只读工具 [skills](docs/EXTENSIONS.md#native-skill-lookup) 分页浏览、按名称和描述检索、按名称读取正文。检索范围包括启动提示词中省略的生效技能。
- **渐进加载预算**：启动提示词只含紧凑目录，不注入 `SKILL.md` 正文；描述超预算时生成完整目录 `rill_meta/extensions/SKILLS.md` 供按需读取，不会静默丢弃 Skill。Docker 会复制完整 Skill 目录（含 `references/`、`templates/`、`scripts/`），保持相对路径语义一致。
- **Rules 只放必要约束**：只有 `kind: constraint` 的规则进入常驻提示词；`kind: guidance` 应改为按需加载的 Skill。规则来源、长度与截断情况记录在 `rill_meta/extensions/prompt_report.json`。
- **MCP 边界**：本轮只提供声明式元数据；`declared`、`enabled`、`callable` 三态分开，MCP Runtime 实现前 `callable` 始终为 false。

完整约定见 [Skills 与声明式插件](docs/EXTENSIONS.md)。

### 预算与定价护栏

- **四态定价**：区分 `complete`（已填输入与输出单价）、`free`（`--free` 或显式 `0/0`）、`partial`（按 `cost_known=false` 处理）与 `unknown`（`cost_known=false`）。
- **严格零预算**：传入 `--max-total-cost 0`（或 `RILL_MAX_TOTAL_COST=0`）时，仅允许显式标记为 `free` 的模型运行，付费、部分定价及未定价模型会在发起请求前被直接拦截。
- **并发上限**：模型配置的 `--max-concurrency N` 在本机/Docker 速率护栏、原生 `team` 协作及批量子 Agent 中统一生效。

---

## 更多文档

- [配置、自定义模型与工作区信任（English）](docs/CONFIGURATION.md)
- [Skills 与声明式插件（English）](docs/EXTENSIONS.md)
- [离线结果核验 `rill report`（English）](docs/REPORTING.md)
- [实证基准测试摘要（English）](docs/BENCHMARKS.md)

## 开源协议

MIT — 详见 [LICENSE](LICENSE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
