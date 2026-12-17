# Rill

**Rill** is a minimal-intrusion autonomous agent runtime built around **stable user-owned goals, free exploration methods, trustworthy accounting, and optional domain packs** (including defensive security auditing).

Rill runs on **Windows (Git Bash / PowerShell)**, **Linux**, **macOS**, and **Docker sandboxes** (with opt-in `--airgap` isolation). The core CLI requires `requests` and `anthropic`. The optional `[ui]` extra installs FastAPI and Uvicorn for Workbench. The `[mcp]` extra installs the SDK for dependency detection only. Connecting MCP servers and managing plugins are still planned.

---

## Architecture

Rill enforces a strict 3-layer separation verified by AST boundary tests (`tests/test_architecture.py`):

```mermaid
flowchart TB
    User["User Intent & Authorization<br/>rill config · TrustStore · goal.json"] --> Agent["Autonomous Decision Loop<br/>Rill ReAct Engine · Custom Models · 4-State Verifier"]
    Pack["Optional Domain Packs (L3)<br/>rill.packs.security (SurfaceMap · tools · playbooks)"] -.loaded via profile.-> Caps
    Agent <--> Caps["General Capabilities<br/>Native team · bash + ToolRegistry · Revisable Memory · 60K Pruner"]
    Caps <--> Kernel["Rill Kernel (L1)<br/>BudgetLedger · Versioned Goal Gate · Bounded Settlement · 3-State Outcome · Docker/Shell"]
```

- **Unified Profiles (`--profile`)**:
  - `neutral`: Pure L1 kernel (zero strategy nudges, zero domain packs).
  - `objective`: L1 kernel + objective stagnation facts only (lowest token overhead on general tasks).
  - `security`: Default auditing/security profile (L3 security pack + verified L2 feedback policies).
- **Custom Model Registry (`rill models`)**: Add any OpenAI-compatible or Anthropic-compatible model endpoint (DeepSeek, GLM, Qwen, Kimi, OpenRouter, Ollama, vLLM, private gateways) with optional per-1M pricing wired directly into `BudgetLedger`.
- **Workspace Trust Gate (`rill config trust`)**: Sensitive overrides in a repository's `.rill/` directory (sandbox, airgap, custom model endpoints, and upcoming skills/MCP/plugins) are ignored until explicitly authorized by the user.

---

## Installation

> Distribution package name on PyPI is **`rill-agent`** (providing the `rill` CLI command and `import rill` Python package).

```bash
# From PyPI (once published)
pip install rill-agent
pip install "rill-agent[mcp]"    # official MCP Python SDK
pip install "rill-agent[ui]"     # local Rill Workbench backend

# Or from source
git clone https://github.com/zel0wisp/rill.git
cd rill
pip install -e .
pip install -e ".[dev]"          # pytest regression suite
pip install -e ".[ui]"           # bundled Workbench UI and HTTP/SSE server
```

### Optional Docker Sandbox Image

```bash
docker build -t rill-sandbox:latest .
```

---

## Quick Start

### 1. Initialize Configuration & Verify Environment

```bash
rill config init
rill doctor
```

### 2. Add Your Own Model (or Use Built-In Presets)

Built-in presets read `DEEPSEEK_API_KEY`, `ZHIPU_API_KEY`, `OPENAI_API_KEY`, or `ANTHROPIC_API_KEY`. You can add any custom endpoint:

```bash
# Example: OpenAI-compatible cloud or local Ollama model with optional USD/1M pricing
rill models add qwen-coder \
  --model qwen3-coder-plus \
  --api-base https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --api-key-env DASHSCOPE_API_KEY \
  --input-price 0.50 --output-price 1.50 \
  --set-default

rill models list
rill models test qwen-coder
```

### 3. Run a Task (`rill run` or Long-Horizon `rill campaign`)

```bash
# General task with lightweight objective profile
rill run \
  --workdir ./my-project \
  --profile objective \
  --goal-tool \
  --settlement \
  --task "Analyze data.csv and write summary.json."

# Defensive security audit with native self-organizing team in Docker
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
  --task "Conduct a defensive security audit and write AUDIT_REPORT.json + patches/*.diff."

# Multi-wave campaign with checkpointing (--resume) and opt-in --airgap
rill campaign \
  --workdir ./large-workspace \
  --out-dir runs/audit_campaign \
  --profile security \
  --max-total-wall-s 10800 \
  --max-total-cost 2.50 \
  --task "Conduct an exhaustive defensive security audit."
```

### 4. Inspect Tasks, Live Events, Dual-Graph & Offline Verification

```bash
# Task lifecycle, unified event stream (JSON / SSE), Dual-Graph export, goal approval & live team steer
rill tasks list
rill tasks show <task_id>
rill tasks events <task_id> --since 0 --sse
rill tasks graph <task_id>
rill tasks goal <task_id> --approve
rill tasks steer <task_id> <member> "Focus on bounds checks in parser.c"
rill tasks stop <task_id>

# Revisable exploration memory (SHA-256 freshness + supersede lineage + graph export)
rill memory --file memory.json query --scope vendor:Acme
rill memory --file memory.json export-graph --workspace ./my-project

# Read-only offline 3-state verification of saved results
rill report runs/audit_campaign/campaign_summary.json \
  --workspace ./large-workspace --require-json AUDIT_REPORT.json

# Launch local Workbench Web UI + HTTP/SSE backend (requires optional [ui] extra)
pip install "rill-agent[ui]"
rill ui --host 127.0.0.1 --port 8787
# Non-loopback bindings require authentication:
rill ui --host 0.0.0.0 --port 8787 --token "$RILL_UI_TOKEN"

# Frontend development (optional, React + TypeScript + Vite in web/)
cd web && npm install && npm run dev
```

---

## Documentation

- [Configuration, Custom Models & Trust](docs/CONFIGURATION.md)
- [Offline Result Verification](docs/REPORTING.md)
- [Empirical Benchmarks Summary](docs/BENCHMARKS.md)

## Defensive Scope & Safety

Rill's security pack is strictly defensive (source localization, root-cause analysis, and patch engineering — no exploit payload generation). Never commit `.env` or API keys.

## License

MIT — see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
