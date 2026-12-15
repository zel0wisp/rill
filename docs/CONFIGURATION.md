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

# Revoke trust at any time
rill config untrust --workspace ./my-repo
```

Trust records are stored locally in `~/.rill/trust.json` (never inside the repository).

## 3. Custom Model Registry (`rill models`)

Rill supports any **OpenAI-compatible** (`openai-chat`, `openai-responses`) or **Anthropic-compatible** (`anthropic`) endpoint:

```bash
# Cloud OpenAI-compatible provider (referencing an env var — recommended)
rill models add qwen-coder \
  --model qwen3-coder-plus \
  --api-base https://dashscope.aliyuncs.com/compatible-mode/v1 \
  --api-key-env DASHSCOPE_API_KEY \
  --input-price 0.50 --cached-price 0.10 --output-price 1.50

# Local keyless Ollama / vLLM server
rill models add ollama-local \
  --model qwen2.5-coder:32b \
  --api-base http://127.0.0.1:11434/v1 \
  --max-concurrency 1

# Manage models
rill models list
rill models show qwen-coder
rill models default qwen-coder
rill models test qwen-coder
rill models remove qwen-coder
```

- **Credential safety**: Prefer `--api-key-env` so keys stay in your shell environment. If you pass `--api-key`, Rill writes it only to `~/.rill/credentials.json` (`0600` on POSIX), never inside a project workspace.
- **Accurate cost tracking**: Supplying `--input-price` / `--cached-price` / `--output-price` (USD per 1M tokens) feeds directly into `BudgetLedger` so `cost_known` stays `true`.

## 4. Environment Diagnostics

Run `rill doctor` (or `rill doctor --json`) to inspect Python, shell, Git, Docker sandbox image readiness, configured models, workspace trust notices, and optional `[mcp]` / `[ui]` extras.
