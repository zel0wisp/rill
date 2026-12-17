# Skills & Declarative Plugins (v1)

Rill extensions are **declarative**: Skills are `SKILL.md` instructions loaded on demand,
and Plugins are `plugin.json` bundles containing Skills, Rules, and MCP metadata. No
arbitrary Python installation or startup hook is executed by this extension layer.

## Source precedence and conflicts

Skill sources are ordered, highest first:

1. **User global** — `~/.rill/skills/`
2. **Workspace** — `<workspace>/.rill/skills/` (requires `--scope skills` trust)
3. **Plugin** — Skills bundled by an active declarative Plugin (`plugin:<name>`)

A user-global Skill therefore always wins a same-name conflict against a workspace Skill,
**even when that workspace is trusted**. Plugins are lower priority than both.

The effective record is returned by `list_skills()` / `rill skills list`; every other
discovered version stays visible in `conflicts` (and `list_skill_entries()` returns every
record). Plugins use the same rule (user global > workspace), with conflicts retained in
the same way.

## Trust is explicit and additive

`TrustStore.grant()` merges scopes: granting `skills` never removes an existing `plugins`
grant. Revoking a single scope from a legacy wildcard grant preserves the other
currently supported scopes. Both positions of `--workspace` (before or after
`trust` / `untrust`) are supported:

```bash
rill config trust --workspace ./repo --scope skills
rill config untrust --workspace ./repo --scope skills   # keep other scopes
rill config untrust --workspace ./repo                   # revoke everything
```

The Workbench extension page uses a dedicated endpoint that only accepts explicitly
selected `skills` and/or `plugins` scopes. It never grants `config`, `models`, or `mcp`
implicitly. The extension list/install/toggle/trust operations all use the workspace
shown at the top of that page; the server startup directory is never used as a fallback.

## Installation and updates

Installing an extension whose name already exists returns a conflict unless replacement
is explicitly requested (`--overwrite` in the CLI, or the confirmation dialog/API
`overwrite: true` in Workbench). The update is staged in a temporary sibling directory,
copied with symlink-escape checks, integrity-verified with a SHA-256 tree manifest, and
only then swapped into place. A failed validation or copy leaves the previous version
intact.

## Enable/disable scope

`extensions.json` is versioned (`version: 2`). Legacy `disabled_skills` /
`disabled_plugins` name lists are still read as **global** disables and are preserved on
write. For each source the most specific setting wins: workspace, then global,
then legacy name. An explicit enable can override a legacy disable without changing the
same name in other workspaces or sources.

New toggles are stored under `disabled_scoped_skills` / `disabled_scoped_plugins` keyed by
workspace and by `(source, plugin, name)`. Toggling a Skill/Plugin in workspace A does not
change workspace B or the global source. `--source` selects a specific conflicting source;
`--global` in the CLI applies a toggle to all workspaces.

## Progressive loading and budgets

The startup prompt includes only a catalog (name, short description, path). `SKILL.md`
bodies are never inlined. The startup budgets are configurable:

| Environment variable | Default | Meaning |
| :--- | ---: | :--- |
| `RILL_SKILL_DESCRIPTION_MAX_CHARS` | `200` | Per-skill description cap in the prompt |
| `RILL_SKILL_CATALOG_MAX_CHARS` | `6000` | Total Skill catalog prompt budget |
| `RILL_PLUGIN_RULE_MAX_CHARS` | `8000` | Per-rule-file cap |
| `RILL_PLUGIN_RULES_TOTAL_MAX_CHARS` | `24000` | Total injected Rules budget |

If descriptions exceed the catalog budget, a compact name/source/path index is used. If
even that exceeds the budget, the prompt lists as many entries as fit and points to the
complete catalog at `rill_meta/extensions/SKILLS.md` (mounted as
`/session/rill_meta/extensions/SKILLS.md` in Docker). The complete catalog always contains
every active Skill. The runner builds the prompt and catalog from the same discovery
pass. When only the path fits, Rill supplies just that pointer. If even the path cannot
fit, the catalog stays on disk and the report records `budget_too_small`. Increase
`RILL_SKILL_CATALOG_MAX_CHARS` to restore the pointer.

Docker staging copies the **whole** Skill directory (`SKILL.md` plus `references/`,
`templates/`, `scripts/`, etc.), preserving relative-path semantics between local and
container runs. Staging files never executes them. `--no-extensions` is propagated through
team members, CLI sub-agents, campaigns, and Docker runs.

## Native skill lookup

When extensions are enabled and the run has active skills, the model and its team
share one read-only `skills` tool. It works even when the startup prompt cannot fit
a single entry. Example calls:

```json
{"action":"list","offset":0,"limit":10}
{"action":"search","query":"monthly report"}
{"action":"read","name":"monthly-report"}
```

List and search return up to 20 results per page (10 by default), including source
and a short description. Search uses the full name and description, including text
beyond the preview. All whitespace-separated terms must match, ignoring case.
Exact names rank first, then matches in the name, then alphabetical order.
This is text search with no embedding service or extra model call.

Read accepts only an exact name from the current run's active catalog. It returns
the file path for relative references and up to 6,000 characters from `SKILL.md`.
For any action, pass `next_offset` back as `offset` until it is null. The index is a
snapshot of the enabled, trusted sources at startup. Begin a new run after changing
trust or installing skills. Docker uses the host-selected catalog with container
paths. `--no-extensions` omits the tool.

## Rules: constraints only in the always-on prompt

Plugin `rules` entries may be a path (legacy shorthand, treated as `constraint`) or an
object:

```json
{"path": "rules/auth.md", "kind": "constraint"}
{"path": "rules/background.md", "kind": "guidance"}
```

Only `constraint` rules are injected. `guidance` entries are intentionally skipped from
the permanent prompt: non-essential operational advice belongs in a Skill loaded on demand.
The rule injection report records plugin/source, file, kind, original and injected lengths,
and truncation reasons; it is written to `rill_meta/extensions/prompt_report.json` and is
available from `GET /api/v1/extensions` as `rule_report`. The total includes headings
and separators. Individual file counts describe only the rule text.

## MCP product boundary

This round supports **declarative MCP metadata only**. Each server has three independent
states: `declared` (present in `plugin.json`), `enabled` (owning plugin active), and
`callable` (always `false` until a runtime is implemented). UI and API return all three;
"declared" or "enabled" must not be read as "connected". Public plugin records expose
server names and states only. Command arguments, environment values and headers stay local.

## Worker diagnostics

Each automation launch/recovery writes its own `campaign_meta/worker.stderr.<round>.log`.
On abnormal exit only the current round's log is inspected, and only a bounded tail is read
to extract the last diagnostic line; previous rounds are never mixed in and large logs are
not read in full.
