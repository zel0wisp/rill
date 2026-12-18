# Rill

**English** | [简体中文](README.zh-CN.md)

**Rill** is a minimal-intrusion autonomous agent runtime built around **stable user-owned goals, free exploration methods, trustworthy cost accounting, and optional domain packs** (including defensive security auditing).

Rill runs natively on **Windows (PowerShell / Git Bash)**, **Linux**, **macOS**, and **Docker sandboxes** (with opt-in `--airgap` isolation). It ships with both a full CLI (`rill`) and an optional local Web Workbench (`rill ui`) for real-time multi-turn chat, task monitoring, and exploration graph inspection.

> **Execution & Safety Notice**
> In `--sandbox local` mode, Rill runs shell commands directly on your machine with your user permissions. For untrusted repositories or long-horizon audits, use `--sandbox docker` (and optionally `--airgap`). Rill's security pack is strictly defensive (localization, root-cause analysis, and patch engineering — no exploit generation).

---

## How It Works

Rill keeps the core agent loop lightweight and gives the model real execution primitives rather than rigid scripts:

- **Minimal-intrusion core loop**: A ReAct loop with shell execution, workspace file access, context pruning, and structured tool metadata. Core runtime dependencies are just `requests` and `anthropic`.
- **Versioned user-owned goals (`goal.json`)**: The user owns the authoritative goal. The agent can propose revisions (`proposed_revision`), which only take effect after explicit user approval — preventing silent goal drift.
- **Self-organizing teams (`--team-tool`)**: On complex tasks, the agent can dynamically spawn, message, wait on, and stop specialist teammates sharing a unified budget and guardrails, while you can steer any member live.
- **Long-horizon campaigns (`rill campaign`)**: Multi-wave execution with checkpointing (`--resume`), isolated output directories, a stall Watchdog, and bounded settlement so runs wrap up cleanly instead of looping forever.
- **Revisable exploration memory (`rill memory`)**: Store scoped facts/findings with SHA-256 file freshness checks and explicit `supersede` lineage when workspace evidence disproves stale notes.
- **Honest 4-state cost accounting**: Models are classified as `complete`, `free`, `partial`, or `unknown` pricing so unpriced tokens are never silently billed as \$0.
- **Strict 3-layer architecture**: Core kernel, feedback policies, and optional domain packs are cleanly separated and verified by AST boundary tests (`tests/test_architecture.py`).

```mermaid
flowchart TB
    User["User Intent & Authorization<br/>rill config · TrustStore · goal.json"] --> Agent["Autonomous Decision Loop<br/>Rill ReAct Engine · Custom Models · 4-State Verifier"]
    Pack["Optional Domain Packs (L3)<br/>rill.packs.security (SurfaceMap · tools · playbooks)"] -.loaded via profile.-> Caps
    Agent <--> Caps["General Capabilities<br/>Native team · bash + ToolRegistry · Revisable Memory · Context Pruner"]
    Caps <--> Kernel["Rill Kernel (L1)<br/>BudgetLedger · Versioned Goal Gate · Bounded Settlement · 3-State Outcome · Docker/Shell"]
```

---

## Requirements

- **Python** `3.10+`
- **Git** (recommended for workspace inspection and patch generation)
- **Docker** (optional — required only for `--sandbox docker` and `--airgap`)
- **Node.js 18+** (optional — only needed if developing the frontend in `web/`; prebuilt static assets are already bundled in the Python package)

---

## Installation

Install from source (recommended while iterating on `main`):

```bash
git clone https://github.com/zel0wisp/rill.git
cd rill

# Core CLI
pip install -e .

# Core CLI + local Workbench Web UI (FastAPI + Uvicorn + bundled React SPA)
pip install -e ".[ui]"

# Development & test suite
pip install -e ".[dev,ui]"
```

> The Python distribution package name is **`rill-agent`** (providing the `rill` CLI command and `import rill` Python package).

### Optional: Build the Docker Sandbox Image

```bash
docker build -t rill-sandbox:latest .
```

---

## Quick Start

### 1. Initialize Config & Check Your Environment

```bash
rill config init
rill doctor
```

`rill doctor` checks your Python version, shell, Git, Docker image readiness, configured models, workspace trust status, and whether the optional `[ui]` extra is installed.

### 2. Configure a Model

Rill ships with four built-in presets that read standard environment variables:

| Alias | Default Model ID | Protocol | API Key Env Var |
| :--- | :--- | :--- | :--- |
| `deepseek` | `deepseek-v4-flash` | `openai-chat` | `DEEPSEEK_API_KEY` |
| `glm` | `glm-5.3-flash` | `openai-chat` | `ZHIPU_API_KEY` |
| `openai` | `gpt-6-sol` | `openai-responses` | `OPENAI_API_KEY` |
| `anthropic` | `claude-sonnet-4-6` | `anthropic` | `ANTHROPIC_API_KEY` |

You can also add any **OpenAI-compatible** (`openai-chat`, `openai-responses`) or **Anthropic-compatible** (`anthropic`) endpoint — cloud gateways, Qwen, Kimi, OpenRouter, or local Ollama/vLLM:

```bash
# Example: custom OpenAI-compatible cloud endpoint (recommended: reference an env var)
rill models add qwen-coder \
  --model qwen3-coder-plus \
  --api-base https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --api-key-env DASHSCOPE_API_KEY \
  --input-price 0.50 --output-price 1.50 \
  --set-default

# Example: local keyless Ollama server explicitly marked free ($0/token, cost_known=true)
rill models add ollama-local \
  --model qwen2.5-coder:32b \
  --api-base http://127.0.0.1:11434/v1 \
  --free \
  --max-concurrency 1

# Verify connectivity and latency
rill models list
rill models test qwen-coder
```

> You can also add, edit, rename, discover models from `/v1/models`, and run live latency probes directly inside the Workbench UI under **Settings → Models**.

### 3. Start the Local Workbench UI (`rill ui`)

Requires the optional `[ui]` extra (`pip install -e ".[ui]"`):

```bash
rill ui --host 127.0.0.1 --port 8787
```

Open `http://127.0.0.1:8787` in your browser to start chatting with Rill immediately.

To bind a non-loopback address (e.g., `0.0.0.0`), authentication is strictly enforced:

```bash
rill ui --host 0.0.0.0 --port 8787 --token "your-secret-token"
# Or set RILL_UI_TOKEN in your environment
```

### 4. Run Tasks from the CLI

```bash
# General task with lightweight objective profile
rill run \
  --workdir ./my-project \
  --profile objective \
  --goal-tool \
  --settlement \
  --task "Analyze data.csv and write summary.json."

# Defensive security audit with self-organizing team in Docker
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
  --task "Conduct a defensive security audit and write AUDIT_REPORT.json and patches/*.diff."

# Long-horizon multi-wave campaign with Watchdog and checkpointing (--resume)
rill campaign \
  --workdir ./large-workspace \
  --out-dir runs/audit_campaign \
  --profile security \
  --max-total-wall-s 10800 \
  --max-total-cost 2.50 \
  --task "Conduct a thorough defensive security audit."

# Resume an interrupted campaign from its checkpoint
rill campaign \
  --workdir ./large-workspace \
  --out-dir runs/audit_campaign \
  --resume \
  --task "Continue the defensive security audit."
```

---

## Workbench Web UI (`rill ui`)

### Choose a conversation or an automation

**New chat** handles the current request, including any tool calls it needs, then returns to `idle`. Send another message to continue with the saved transcript. If the agent cannot accept a message, the composer keeps the draft.

**New automation** starts an independent job. Check the workspace, model, sandbox, time, cycles and USD limit before starting. When converting a chat, review the current objective and all recorded follow-up messages. Edit outdated instructions, add constraints, decisions, progress, outstanding questions and expected outputs, then confirm. The latest assistant response is visible for reference and excluded from the new request. The original chat stays available.

Use **Task center** to follow progress, pause, resume or stop. All selected file checks must pass. Choose a minimum size, valid JSON, required top-level keys, minimum lengths for named arrays or a root array, or a JUnit XML report with named tests and no failures, errors or skips. Report checks read the supplied file without running the tests or establishing its freshness. Failed checks feed back into subsequent cycles within the authorized limits. Human sign-off is enabled by default. Signing off rechecks the files against the current goal. Review the contents yourself when quality matters.

For example, set `delivery_checks` on an autonomous campaign to require 100 rows plus manual review. Use this field separately from the legacy `acceptance` and `deliverable` pair.

```json
[
  {"kind": "json_schema", "path": "report.json", "required_keys": ["source"], "nonempty_list_keys": ["rows"], "min_items": 100},
  {"kind": "human_review"}
]
```

Goal decisions now require the exact proposal ID. Inspect `rill tasks goal TASK_ID` before calling `rill tasks goal TASK_ID --approve --proposal-id ID` or using `--reject`. HTTP clients must include `goal.proposed_revision.proposal_id` from the goal endpoint as `proposal_id` in the decision body. On HTTP 409 reload and review the new proposal.

The local worker continues after the tab or web server closes. Restart `rill ui` or run `rill tasks recover` to relaunch pending jobs. An interrupted worker is marked paused. Check the workspace before resuming because a partially completed operation may have changed files. Recovery uses completed cycle checkpoints and the original limits. An exhausted budget requires a new authorization through a new task. No operating system startup service is installed.

```bash
rill tasks list
rill tasks pause <task_id>
rill tasks resume <task_id>
rill tasks stop <task_id>
```

### Resident Worker (background queue)

`AutomationQueue` can hand autonomous jobs to a resident worker daemon that keeps running after the Workbench tab or `rill ui` server closes. The daemon only decides *when* a job starts — each task still executes in its own detached `rill.service.worker` process with the limits pinned at enqueue time.

```bash
rill worker start                 # detached; prints pid, queue and worker status
rill worker status [--json]       # online state, heartbeat, active tasks, queue length
rill worker logs -n 100           # daemon log tail
rill worker stop                  # graceful: waits for active tasks, then pauses with worker_shutdown
rill worker restart
```

Settings live in `~/.rill/worker.json` (`rill worker config --set worker.max_concurrent_tasks=2`, `--set worker.max_concurrent_tasks_per_workspace=1`, `--set worker.auto_recover=false`, `--set worker.max_retries=3`). Budget limits (`budget.daily_limit_usd`, `budget.monthly_limit_usd`, `budget.timezone`) default to `null` (unlimited) and are never enabled on your behalf. Tasks interrupted mid-run are always paused for explicit review — the worker never silently replays an uncertain action. Multiple cooperating workers claim jobs through per-task OS-locked claims and a global queue lock, so a job is never executed twice.

### Recovery rules

- Provider failures are classified (`auth_failed`, `rate_limited`, `provider_unavailable`, `budget_exhausted`, `checkpoint_corrupt`, …). Only pre-start transient failures are retried automatically — bounded by `worker.max_retries` with exponential backoff and the server's `Retry-After`. A task that already started executing is **never** auto-replayed: it pauses for review so an uncertain external side effect is not repeated.
- Explicit user stops and pauses are never auto-resumed. `waiting_approval` and `completed` tasks stay untouched across restarts.
- Corrupt checkpoints raise an explicit error (`检查点损坏`) instead of silently resetting progress.
- Recovery keeps the original goal, the latest goal revision, consumed budget, remaining time and acceptance criteria. `rill tasks show <id>` (and the Workbench task detail) now include a `recovery` view and checkpoint health.

### Global budget (`rill budget`)

Every run also books its cost (parent, team, sub-agents, campaign waves, compaction and retries) into a shared ledger at `$RILL_HOME/budget/global_ledger.json`. Limits are opt-in and default to `null` (unlimited):

```bash
rill budget set --daily 10 --monthly 100 --timezone Asia/Shanghai
rill budget status [--json]     # today/month spend, reservations, remaining, resets
rill budget entries --limit 20  # recent entries per task/category/model
```

Spend is grouped by calendar day and month in the configured IANA timezone (resets at local midnight and on the 1st). Before each paid model request the runtime atomically reserves the estimated cost across processes (per-task cap + global limits) and releases it on failure; exhausted budgets block new paid requests. Free models stay allowed at a zero limit. When a limit is active, models with unknown pricing are refused by default (`budget.unknown_pricing_policy=block`) or, with `allow`, run and record their reported/unknown cost honestly. With global limits, the host reserves the smaller of the paid Docker wave cap and the remaining daily/monthly balance before launch. A wave without its own cap can hold the entire balance. Set a smaller per-task cap for parallel runs. The host settles actual reported costs after each wave. Estimates cannot guarantee an exact provider invoice. Restarting the worker or a task never resets consumed budget.

### Scheduled tasks (`rill schedules`)

Schedules are evaluated by the resident worker (start it with `rill worker start`) and create a fresh independent autonomous task instance for every firing:

```bash
rill schedules create --task "Write the daily report" --workdir ./repo \
  --daily --time 09:00 --timezone Asia/Shanghai \
  --provider qwen --per-run-cost 0.80 --total-budget 20 \
  --acceptance json_valid --deliverable report.json

# other triggers: --at 2026-12-20T09:00:00+08:00 | --every 30m | --weekly --weekdays mon,wed,fri --time 08:30 | --cron "*/15 9-18 * * 1-5"
rill schedules list
rill schedules show <id>            # next run, per-run vs cumulative budget, recent runs
rill schedules update <id> --title "..." --per-run-cost 1.00
rill schedules enable|disable <id>
rill schedules run <id>             # run now (respects budget; --force overrides)
rill schedules remove <id>
```

The daemon identifies each launch separately from the launcher PID, including Windows virtual environments. When it is online, reopening the Workbench leaves pending tasks in its queue. With automatic recovery disabled, opening the UI will not relaunch old jobs. Automatic retries retain their count across requeue and restart. Only explicit manual resume starts a new retry allowance.

Scheduled and manual runs of the same schedule share the overlap guard, even with `--force`. Catch-up keeps the most recent 200 slots and `run_once` selects the latest due time. The lifetime total and open instances survive history trimming. Earlier costs already discarded by a previous version cannot be reconstructed from trimmed history. A damaged global ledger blocks new reservations until restored.

Semantics: one schedule never overlaps itself (a due slot while an instance is unfinished is recorded as `skipped_overlap`); occurrences missed while the machine was off are skipped and recorded as `missed` (`--misfire-policy skip`, default), or only the latest missed slot runs with `run_once`; slots are claimed atomically under an OS lock, so two workers can never create duplicate instances; each instance links back via `summary.schedule_id / schedule_run_id / scheduled_for`; edits only affect future firings — existing instances keep their pinned request. `per_run_cost_usd` is the budget passed to each instance; `total_budget_usd` is a separate cumulative ceiling. DST gaps shift forward to the next valid local time, ambiguous local times use the first occurrence; day/month budget boundaries follow the configured IANA timezone.

### Optional autostart (`rill worker autostart`)

Off by default. User-level registration, no administrator rights required:

```bash
rill worker autostart status [--json]
rill worker autostart enable [--dry-run]     # Windows Task Scheduler (ONLOGON, LIMITED) | macOS LaunchAgent | Linux systemd user unit
rill worker autostart disable
```

Launchers contain only the interpreter path, `RILL_HOME`, `PYTHONPATH` and the daemon module name — never API keys. `--dry-run` prints the exact files and commands without touching the system. **Status:** the command builders are unit-tested for all three platforms; real registration has only been exercised on Windows in a controlled check, while macOS and Linux registration is covered by CI unit tests only and should be verified on those systems before relying on it.

In **New automation**, select **不限** independently for total time, number of cycles, turns per cycle, or task cost. Re-enabling a limit restores the number in the form. A zero budget still requires a free model. Without a task cost limit, paid calls can continue to incur charges. Global daily/monthly budgets, individual tool limits, per-cycle timeouts, stall detection and delivery checks still apply.

For autonomous tasks, the API accepts the explicit string `"unlimited"` for `max_wall_s`, `max_waves` and `max_total_cost`. Use `null` for unlimited `wave_max_turns`. Omitting fields preserves the existing defaults. Pausing and resuming preserves the selected limits.

HTTP clients can opt into `interaction_mode=chat` with `kind=run` or `interaction_mode=autonomous` with `kind=campaign`. Omit the mode to retain legacy execution behavior. Automation controls are POST actions under `/api/v1/tasks/{task_id}/` named `pause`, `resume`, `accept` and `stop`.

- **Inline Goal Governance**: When the agent proposes a goal revision, approve or reject it directly in the chat banner with an optional note.
- **Grouped Work Progress & Usage Popover**: Collapsible step-by-step tool activity alongside live token, cost, turn, and budget utilization indicators.
- **Exploration × Code Asset Dual-Graph**: Interactive pan/zoom graph linking exploration nodes (facts, hypotheses, findings, revisions) to workspace code assets, with SHA-256 freshness indicators, event `seq` playback scrubber, and confined read-only file preview.
- **Activity, Team, Files & Raw Events Tabs**: Inspect structured timelines, send live steer directives to active teammates, preview workspace/session artifacts safely, and export raw JSONL event streams.
- **Settings & Diagnostics**: Manage custom models (add, edit, rename, delete, restore built-ins, catalog discovery, live probe), switch Dark / Light / System themes and accent colors, review `rill doctor` diagnostics, and grant or revoke workspace trust.

### Workbench Phase 3: Task Center, Schedules and Background Service

- **Task Center / History** now filter (all / active / waiting approval / blocked / paused / completed / stopped / failed), search (title, objective, task id) and paginate **on the server** (`GET /api/v1/tasks?status=&group=&q=&limit=&offset=` returns `total/has_more`), so tasks beyond the latest 100 remain searchable and reachable. Legacy `count/tasks` fields are unchanged.
- **Scheduled tasks page** (sidebar "定时任务"): lists each schedule's trigger, timezone, next run, per-run and cumulative budget, spend and unfinished instances; create (once / interval / daily / weekly / cron), edit (future firings only), enable/disable, run now, delete, and expand run history with links to the created task instances.
- **Settings** adds three sections (existing model management kept):
  - **Background service**: worker online state, PID, heartbeat, active tasks, queue length, max concurrency, today/month spend and remaining budget, auto recovery and autostart status; start/restart/stop, logs, concurrency and heartbeat config; autostart enable/disable with a dry-run preview (opt-in, launchers contain no secrets).
  - **Budget & cost**: global daily/monthly limits, reset timezone, unknown-pricing policy, today/month settled/reserved/remaining, reset times and recent ledger entries. Saved to `worker.json` without resetting consumed spend.
  - **Execution & recovery policy**: `auto_recover`, max retries, exponential backoff base/max, stale detection and shutdown grace settings with explanations.
- **Task detail** now shows current stage, latest checkpoint health (waves / last completed wave), elapsed time, used vs. max budget, attempts, next retry, outcome category, latest abnormal reason and recovery history; pause/resume/stop controls remain available.

HTTP API (same local token auth as before): `GET /api/v1/worker/status|logs|config|autostart`, `POST /api/v1/worker/start|stop|restart|autostart/enable|autostart/disable`, `PUT /api/v1/worker/config`, `GET|PUT /api/v1/budget`, `GET /api/v1/budget/entries`, `GET|POST /api/v1/schedules`, `GET|PUT|DELETE /api/v1/schedules/{id}`, `POST /api/v1/schedules/{id}/enable|disable|run`, `GET /api/v1/schedules/{id}/runs`.

### Chat Slash Commands

Inside the Workbench chat composer, type `/` to access quick actions:

| Command | Action |
| :--- | :--- |
| `/goal <new objective>` | Revise the authoritative task goal and bump its version |
| `/steer <member> <message>` | Send a live steering directive to a specific team member |
| `/graph` | Switch to the Exploration × Asset Dual-Graph tab |
| `/files` | Open the workspace artifacts & file preview panel |
| `/stop` | Request a clean stop for the running task |
| `/export` | Download the current task snapshot and event stream as JSON |

---

## CLI Reference

| Command | Description |
| :--- | :--- |
| `rill run --task "..." [options]` | Run a single-session agent task (`--workdir`, `--profile`, `--mode`, `--provider`, `--model`, `--sandbox`, `--airgap`, `--goal-tool`, `--team-tool`, `--settlement`, `--max-turns`, `--max-wall-s`, `--max-total-cost`, `--memory-file`) |
| `rill campaign --task "..." [options]` | Run a long-horizon multi-wave campaign with Watchdog and checkpointing (`--out-dir`, `--resume`, `--max-waves`, `--wave-max-wall-s`, `--wave-max-turns`, `--max-total-wall-s`, `--max-total-cost`, `--stall-timeout-s`) |
| `rill tasks list \| show \| events \| graph \| goal \| steer \| stop` | Inspect tracked tasks, stream structured events (`--since`, `--type`, `--sse`), export Dual-Graph JSON, approve/reject/revise goals, steer teammates, or stop a running task across processes |
| `rill models list \| show \| add \| remove \| default \| test` | Manage built-in and custom OpenAI/Anthropic-compatible endpoints, set the default model, and test live connectivity |
| `rill config init \| show \| set \| trust \| untrust` | Initialize `~/.rill/`, inspect resolved settings with per-key provenance, set global defaults, and manage workspace trust |
| `rill skills list \| show \| enable \| disable \| install \| remove` | Discover, inspect, toggle, and install `SKILL.md` extensions (workspace skills require `trust --scope skills`; `--source` selects a conflicting source and `--global` applies a toggle to all workspaces) |
| `rill plugins list \| show \| enable \| disable \| install \| remove` | Manage declarative plugin packs (`plugin.json` bundling `skills`, `rules`, and `mcp_servers` declarations; workspace plugins require `trust --scope plugins`; conflicts keep every source visible) |
| `rill memory [--file PATH] query \| list \| show \| record \| supersede \| evidence \| freshness \| export-graph` | Query, record, supersede, verify SHA-256 freshness, and export revisable exploration memory (`$RILL_MEMORY_FILE`) |
| `rill report <summary_path> [checks]` | Offline read-only 3-state verification of saved run/campaign results (`--workspace`, `--require-file`, `--require-json`, `--sha256`, `--journal`, `--metrics`) |
| `rill doctor [--workspace PATH] [--json]` | Diagnose Python, shell, Git, Docker, model readiness, trust notices, and optional extras |
| `rill ui [--host] [--port] [--token]` | Start the local Rill Workbench HTTP/SSE server and Web UI (requires `[ui]` extra) |

Run `rill <command> --help` for the complete list of flags on any subcommand.

---

## Profiles, Configuration & Workspace Trust

### Profiles (`--profile`)

| Profile | Behavior | Recommended Use |
| :--- | :--- | :--- |
| `neutral` | Pure L1 kernel — zero strategy nudges, zero domain packs | Clean baseline and minimal-prompt tasks |
| `objective` | L1 kernel + objective stagnation facts only | General coding, analysis, and lowest token overhead |
| `security` | L1 kernel + L3 security pack + verified L2 feedback policies | Defensive security auditing and vulnerability localization |

### Configuration Precedence

Rill resolves settings in strict order (highest priority first) and shows every key's origin via `rill config show`:

1. **Environment variables** (`RILL_PROFILE`, `RILL_MODE`, `RILL_MODEL`, `RILL_EFFORT`, `RILL_SANDBOX`, `RILL_DOCKER_IMAGE`, `RILL_AIRGAP`, `RILL_MAX_TURNS`, `RILL_MAX_TOTAL_COST`)
2. **Workspace config** (`<workspace>/.rill/config.json`) — sensitive keys require explicit user trust
3. **User global config** (`~/.rill/config.json`, or `$RILL_HOME/config.json`)
4. **Built-in defaults**

### Workspace Trust Gate

Opening an untrusted repository will **never** silently override your sandbox, disable `--airgap`, or redirect model endpoints. Sensitive keys inside `<workspace>/.rill/` and workspace-declared models are ignored until you authorize that directory:

```bash
# Authorize a reviewed workspace
rill config trust --workspace ./my-repo --scope config --scope models

# Adding a scope preserves existing grants
rill config trust --workspace ./my-repo --scope skills

# Revoke one scope, or all trust at any time
rill config untrust --workspace ./my-repo --scope skills
rill config untrust --workspace ./my-repo
```

Trust records are stored locally in `~/.rill/trust.json` and API keys passed via `--api-key` are written only to `~/.rill/credentials.json` (never inside your repository).

### Skills & Declarative Plugins (v1)

- **Precedence**: User-global Skills beat same-name workspace Skills even when the workspace is trusted; workspace beats plugin bundles. Every shadowed version stays visible as a conflict record, and the effective version is shown in CLI/Workbench.
- **Explicit trust**: The Workbench extension page grants only the `skills` and/or `plugins` scopes the user selects; it never implicitly grants `config`, `models`, or `mcp`. Grants are additive and can be revoked per scope.
- **Safe installs**: A same-name install is a 409 conflict unless replacement is explicitly confirmed. Copies happen in a temporary sibling directory with SHA-256 integrity verification and only then replace the old version; failures keep the original.
- **Scoped toggles**: Enable/disable state is keyed by workspace, source, and owning plugin; legacy `extensions.json` name lists migrate smoothly. Toggling in one workspace never changes another workspace or the global source.
- **Skill lookup**: The model can use the read-only [skills tool](docs/EXTENSIONS.md#native-skill-lookup) to list active skills, search their names and descriptions, and read a selected file in pages. Search includes entries omitted from the prompt.
- **Progressive budgets**: Startup prompts contain only a compact catalog (never `SKILL.md` bodies). When descriptions exceed the configurable budget, a full catalog is written to `rill_meta/extensions/SKILLS.md` and referenced; no Skill is silently dropped. Docker copies complete Skill trees (`references/`, `templates/`, `scripts/`) so relative paths stay identical.
- **Rules are constraints**: Only `kind: constraint` rules enter the always-on prompt; `kind: guidance` belongs in on-demand Skills. Injection sources, lengths, and truncation are reported in `rill_meta/extensions/prompt_report.json`.
- **MCP boundary**: This release exposes declarative MCP metadata only; `declared`, `enabled`, and `callable` are distinct and `callable` remains false until an MCP runtime exists.

See [Skills & Declarative Plugins](docs/EXTENSIONS.md) for the full contract.

### Budget & Pricing Guardrails

- **4-state pricing**: `complete` (both input & output price provided), `free` (`--free` or explicit `0/0`), `partial` (treated as `cost_known=false`), and `unknown` (`cost_known=false`).
- **Strict zero budget**: Passing `--max-total-cost 0` (or `RILL_MAX_TOTAL_COST=0`) allows only explicitly `free` models and blocks paid, partial, or unknown-price models before any request is sent.
- **Concurrency limits**: `--max-concurrency N` on any model profile is enforced across local/Docker guards, native `team` teammates, and batch sub-agents.

---

## Documentation

- [Configuration, Custom Models & Workspace Trust](docs/CONFIGURATION.md)
- [Skills & Declarative Plugins (v1)](docs/EXTENSIONS.md)
- [Offline Result Verification (`rill report`)](docs/REPORTING.md)
- [Empirical Benchmarks Summary](docs/BENCHMARKS.md)

## License

MIT — see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
