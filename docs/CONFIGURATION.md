# Configuration, Custom Models & Workspace Trust

## 1. Configuration Precedence & Provenance

Rill resolves configuration in explicit layers (highest precedence first) and tracks the source of every effective key (`rill config show`):

1. **Environment variables** (`RILL_PROFILE`, `RILL_MODE`, `RILL_MODEL`, `RILL_EFFORT`, `RILL_SANDBOX`, `RILL_DOCKER_IMAGE`, `RILL_AIRGAP`, `RILL_MAX_TURNS`, `RILL_MAX_TOTAL_COST`)
2. **Workspace config** (`<workspace>/.rill/config.json`) — sensitive keys require explicit trust
3. **User global config** (`~/.rill/config.json`, or `$RILL_HOME/config.json`)
4. **Built-in defaults**

```bash
rill config init
rill config set profile objective
rill config show
```

## 2. Workspace Trust Authorization

Opening or auditing an untrusted repository should never silently redirect API traffic, disable sandbox boundaries, or activate unreviewed extensions.

Sensitive workspace keys (`sandbox`, `docker_image`, `airgap`, `default_model`, `mcp_servers`, `plugins`, `skills`) and workspace-declared models (`<workspace>/.rill/models.json`) are **ignored by default** until you explicitly authorize that directory:

```bash
# Trust a reviewed workspace (all scopes or specific scopes)
rill config trust --workspace ./my-repo --scope config --scope models

# Grants are additive: this keeps config/models and adds skills
rill config trust --workspace ./my-repo --scope skills

# Revoke one scope, or all trust at any time
rill config untrust --workspace ./my-repo --scope skills
rill config untrust --workspace ./my-repo
```

Trust records are stored locally in `~/.rill/trust.json` (never inside the repository).
The Workbench extension page only grants explicitly selected `skills`/`plugins` scopes,
never `config`, `models`, or `mcp`; see [Extensions](EXTENSIONS.md).

## 3. Custom Model Registry (`rill models`)

Rill supports any **OpenAI-compatible** (`openai-chat`, `openai-responses`) or **Anthropic-compatible** (`anthropic`) endpoint:

```bash
# Cloud OpenAI-compatible provider (referencing an env var — recommended)
rill models add qwen-coder \
  --model qwen3-coder-plus \
  --api-base https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --api-key-env DASHSCOPE_API_KEY \
  --input-price 0.50 --cached-price 0.10 --output-price 1.50

# Local keyless Ollama / vLLM server (explicitly marked free -> $0/token, cost_known=true)
rill models add ollama-local \
  --model qwen2.5-coder:32b \
  --api-base http://127.0.0.1:11434/v1 \
  --free \
  --max-concurrency 1

# Manage models (`default` writes to unified `config.json`, shared by doctor/run/campaign)
rill models list
rill models show qwen-coder
rill models default qwen-coder
rill models test qwen-coder
rill models remove qwen-coder
```

- **Unified Default Model Source**: `rill models default <alias>`, `rill config set default_model <alias>`, and `RILL_MODEL=<alias>` all read/write the same configuration pipeline, so `rill doctor`, `rill models list`, `rill run`, and `rill campaign` always agree. Unknown aliases raise a clear error instead of falling back to another provider.
- **Credential Safety**: Prefer `--api-key-env` so keys stay in your shell environment. If you pass `--api-key`, Rill writes it only to `~/.rill/credentials.json` (`0600` on POSIX), never inside a project workspace.
- **4-State Pricing Semantics (Zero Underestimation)**:
  - `complete`: Both `--input-price` and `--output-price` (USD / 1M tokens) supplied (omitted `--cached-price` conservatively defaults to `--input-price`) → `cost_known=true`.
  - `free`: Explicitly marked `--free` (or both input and output explicitly `0`) → `$0.00`, `cost_known=true`.
  - `partial`: Only one side present (rejected by `rill models add`; if hand-edited in `models.json`, treated as `cost_known=false` so missing output/input costs are never silently billed at `$0`).
  - `unknown`: No pricing configured → `cost_known=false`.
- **Provider selection**: `--provider` selects a registered endpoint by alias. With an explicit provider, `--model` can specify an API model ID on that endpoint. An override does not inherit the price of a different model. Without a provider, use a registered alias or a unique model ID. If multiple endpoints serve that ID, specify `--provider`.
- **Zero budget** (`--max-total-cost 0` / `RILL_MAX_TOTAL_COST=0`): Only explicitly free models are eligible. Paid, unknown and partial prices are rejected before a request. Use `--profile neutral` or `objective` without a separate verifier. An unpriced local endpoint must also be marked free. Negative caps are rejected.
- **Model Concurrency Enforcement (`--max-concurrency N`)**: Enforced across local/Docker `RateLimitGuard` (for `max_concurrency <= 1`), native `TeamManager` (`min(team_concurrency, model.max_concurrency)`), and batch sub-agent execution (`spawn_subagent_batch`).

## 4. Environment Diagnostics

Run `rill doctor` (or `rill doctor --json`) to inspect Python, shell, Git, Docker sandbox image readiness, configured models, workspace trust notices, and optional `[mcp]` / `[ui]` extras.
