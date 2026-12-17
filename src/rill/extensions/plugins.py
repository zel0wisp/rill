"""Declarative Plugin Registry (v1) with provenance and workspace trust gating.

Plugins v1 are strictly declarative bundles (`plugin.json`):
  - `skills`: list of relative directories containing `<skill>/SKILL.md` (or a direct `SKILL.md`)
  - `rules`: list of relative Markdown rule files injected into the agent prompt
  - `mcp_servers`: declarative MCP server entries (surfaced now; executed when MCP runtime is enabled)

No arbitrary Python installation or startup hooks are ever executed.
Workspace plugins (`<workspace>/.rill/plugins/`) remain inactive until explicitly authorized
via `rill config trust --workspace <dir> --scope plugins`.
"""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from rill.config.settings import (
    TrustStore,
    _atomic_write_json,
    _load_json_dict,
    get_rill_home,
)

_EXT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_RULE_FILE_CHARS = 8_000
MAX_TOTAL_RULES_CHARS = 24_000


def validate_extension_name(name: str, *, kind: str = "extension") -> str:
    cleaned = str(name or "").strip()
    if not cleaned or not _EXT_NAME_RE.match(cleaned) or cleaned in (".", ".."):
        raise ValueError(
            f"Invalid {kind} name {name!r}: use 1-64 alphanumeric, '.', '_', or '-' characters."
        )
    return cleaned


def _resolve_contained(root: Path, rel: str, *, label: str) -> Path:
    if not isinstance(rel, str) or not rel.strip():
        raise ValueError(f"{label} must be a non-empty relative path")
    p = Path(rel.strip())
    if p.is_absolute():
        raise ValueError(f"{label} {rel!r} must be relative, not absolute")
    root_res = root.resolve()
    target = (root_res / p).resolve()
    try:
        target.relative_to(root_res)
    except ValueError as exc:
        raise ValueError(f"{label} {rel!r} escapes plugin root") from exc
    return target


def _safe_copy_tree(src_root: Path, dst_root: Path) -> None:
    """Copy a directory tree while refusing symlinks that escape src_root."""
    src_res = src_root.resolve()
    if dst_root.exists():
        shutil.rmtree(dst_root)
    dst_root.mkdir(parents=True, exist_ok=True)
    for item in src_res.rglob("*"):
        rel = item.relative_to(src_res)
        if item.is_symlink():
            target = item.resolve()
            try:
                target.relative_to(src_res)
            except ValueError as exc:
                raise ValueError(f"Refusing symlink escaping source directory: {rel.as_posix()}") from exc
        dest = dst_root / rel
        if item.is_dir():
            dest.mkdir(parents=True, exist_ok=True)
        elif item.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dest)


def _load_extensions_state(home: Path) -> dict[str, Any]:
    data = _load_json_dict(home / "extensions.json")
    disabled_plugins = data.get("disabled_plugins")
    disabled_skills = data.get("disabled_skills")
    return {
        "disabled_plugins": sorted({str(x) for x in disabled_plugins if isinstance(x, str)})
        if isinstance(disabled_plugins, list)
        else [],
        "disabled_skills": sorted({str(x) for x in disabled_skills if isinstance(x, str)})
        if isinstance(disabled_skills, list)
        else [],
    }


def _save_extensions_state(home: Path, state: dict[str, Any]) -> None:
    _atomic_write_json(home / "extensions.json", state)


@dataclass
class PluginInfo:
    name: str
    version: str
    description: str
    source: str  # "user" | "workspace"
    root_dir: str
    manifest_path: str
    author: str = ""
    skills_dirs: list[str] = field(default_factory=list)
    rule_files: list[str] = field(default_factory=list)
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    enabled: bool = True
    trusted: bool = True
    active: bool = True
    blocked_reason: str = ""
    errors: list[str] = field(default_factory=list)

    @property
    def mcp_server_names(self) -> list[str]:
        return sorted(self.mcp_servers.keys())

    def to_public_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["mcp_server_names"] = self.mcp_server_names
        return d


def parse_plugin_manifest(plugin_dir: Path, *, source: str, trusted: bool, enabled: bool) -> PluginInfo:
    """Parse and validate a declarative `plugin.json` inside `plugin_dir`."""
    manifest_path = plugin_dir / "plugin.json"
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("plugin.json must be a JSON object")

    name = validate_extension_name(str(raw.get("name") or plugin_dir.name), kind="plugin")
    version = str(raw.get("version") or "0.1.0").strip() or "0.1.0"
    description = str(raw.get("description") or "").strip()
    author = str(raw.get("author") or "").strip()

    errors: list[str] = []
    skills_dirs: list[str] = []
    raw_skills = raw.get("skills")
    if raw_skills is None:
        default_skills = plugin_dir / "skills"
        if default_skills.is_dir():
            skills_dirs.append(str(default_skills.resolve()))
    elif isinstance(raw_skills, list):
        for rel in raw_skills:
            try:
                resolved = _resolve_contained(plugin_dir, str(rel), label="skills path")
                if resolved.exists():
                    skills_dirs.append(str(resolved))
                else:
                    errors.append(f"skills path not found: {rel}")
            except ValueError as exc:
                errors.append(str(exc))
    else:
        errors.append("plugin.json `skills` must be a list of relative paths")

    rule_files: list[str] = []
    raw_rules = raw.get("rules")
    if raw_rules is None:
        default_rules = plugin_dir / "rules"
        if default_rules.is_dir():
            for md in sorted(default_rules.glob("*.md")):
                if md.is_file():
                    try:
                        resolved = _resolve_contained(plugin_dir, str(md.relative_to(plugin_dir)), label="rule file")
                        rule_files.append(str(resolved))
                    except ValueError as exc:
                        errors.append(str(exc))
    elif isinstance(raw_rules, list):
        for rel in raw_rules:
            try:
                resolved = _resolve_contained(plugin_dir, str(rel), label="rule file")
                if resolved.is_file():
                    rule_files.append(str(resolved))
                else:
                    errors.append(f"rule file not found: {rel}")
            except ValueError as exc:
                errors.append(str(exc))
    else:
        errors.append("plugin.json `rules` must be a list of relative file paths")

    mcp_servers: dict[str, dict[str, Any]] = {}
    raw_mcp = raw.get("mcp_servers")
    if raw_mcp is not None:
        if isinstance(raw_mcp, dict):
            for srv_name, cfg in raw_mcp.items():
                try:
                    valid_srv = validate_extension_name(str(srv_name), kind="mcp_server")
                except ValueError as exc:
                    errors.append(str(exc))
                    continue
                if isinstance(cfg, dict):
                    mcp_servers[valid_srv] = dict(cfg)
                else:
                    errors.append(f"mcp_servers[{srv_name!r}] must be an object")
        else:
            errors.append("plugin.json `mcp_servers` must be an object")

    blocked_reason = ""
    if not trusted:
        blocked_reason = "untrusted_workspace"
    elif not enabled:
        blocked_reason = "disabled"
    elif errors:
        blocked_reason = "invalid_manifest"

    active = trusted and enabled and not errors
    return PluginInfo(
        name=name,
        version=version,
        description=description,
        source=source,
        root_dir=str(plugin_dir.resolve()),
        manifest_path=str(manifest_path.resolve()),
        author=author,
        skills_dirs=skills_dirs,
        rule_files=rule_files,
        mcp_servers=mcp_servers,
        enabled=enabled,
        trusted=trusted,
        active=active,
        blocked_reason=blocked_reason,
        errors=errors,
    )


class PluginRegistry:
    """Discovers, validates, enables/disables, and installs declarative plugins."""

    def __init__(self, *, home: Path | None = None, workspace: Path | None = None) -> None:
        self.home = Path(home) if home is not None else get_rill_home()
        self.workspace = Path(workspace).expanduser().resolve() if workspace is not None else None
        self.trust_store = TrustStore(self.home / "trust.json")

    @property
    def user_plugins_dir(self) -> Path:
        return self.home / "plugins"

    def _scan_dir(self, base: Path, *, source: str, trusted: bool, disabled: set[str]) -> list[PluginInfo]:
        if not base.is_dir():
            return []
        found: list[PluginInfo] = []
        for entry in sorted(base.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir():
                continue
            manifest = entry / "plugin.json"
            if not manifest.is_file():
                continue
            try:
                raw_name = json.loads(manifest.read_text(encoding="utf-8")).get("name") or entry.name
            except (OSError, json.JSONDecodeError, AttributeError):
                raw_name = entry.name
            enabled = str(raw_name) not in disabled and entry.name not in disabled
            try:
                info = parse_plugin_manifest(entry, source=source, trusted=trusted, enabled=enabled)
            except Exception as exc:
                info = PluginInfo(
                    name=str(raw_name),
                    version="0.0.0",
                    description="",
                    source=source,
                    root_dir=str(entry.resolve()),
                    manifest_path=str(manifest.resolve()),
                    enabled=enabled,
                    trusted=trusted,
                    active=False,
                    blocked_reason="invalid_manifest" if trusted else "untrusted_workspace",
                    errors=[str(exc)],
                )
            found.append(info)
        return found

    def list_plugins(self, *, include_untrusted: bool = True) -> list[PluginInfo]:
        state = _load_extensions_state(self.home)
        disabled = set(state["disabled_plugins"])
        by_name: dict[str, PluginInfo] = {}

        for p in self._scan_dir(self.user_plugins_dir, source="user", trusted=True, disabled=disabled):
            by_name[p.name] = p

        if self.workspace is not None:
            ws_dir = self.workspace / ".rill" / "plugins"
            ws_trusted = self.trust_store.is_trusted(self.workspace, "plugins")
            if ws_trusted or include_untrusted:
                for p in self._scan_dir(ws_dir, source="workspace", trusted=ws_trusted, disabled=disabled):
                    # Trusted workspace plugins override user plugins of the same name;
                    # untrusted workspace plugins never shadow an active user plugin.
                    if p.trusted or p.name not in by_name:
                        by_name[p.name] = p

        return sorted(by_name.values(), key=lambda x: x.name.lower())

    def get(self, name: str, *, include_untrusted: bool = True) -> PluginInfo | None:
        for p in self.list_plugins(include_untrusted=include_untrusted):
            if p.name == name:
                return p
        return None

    def set_enabled(self, name: str, *, enabled: bool) -> PluginInfo:
        plug = self.get(name, include_untrusted=True)
        if plug is None:
            raise KeyError(f"Unknown plugin: {name!r}")
        state = _load_extensions_state(self.home)
        disabled = set(state["disabled_plugins"])
        if enabled:
            disabled.discard(plug.name)
        else:
            disabled.add(plug.name)
        state["disabled_plugins"] = sorted(disabled)
        _save_extensions_state(self.home, state)
        updated = self.get(plug.name, include_untrusted=True)
        assert updated is not None
        return updated

    def install_from_dir(self, source_dir: Path, *, overwrite: bool = False) -> PluginInfo:
        src = Path(source_dir).expanduser().resolve()
        if not src.is_dir():
            raise ValueError(f"Plugin source directory not found: {src}")
        manifest = src / "plugin.json"
        if not manifest.is_file():
            raise ValueError(f"Missing plugin.json in {src}")
        parsed = parse_plugin_manifest(src, source="user", trusted=True, enabled=True)
        if parsed.errors:
            raise ValueError("Invalid plugin manifest: " + "; ".join(parsed.errors))

        self.user_plugins_dir.mkdir(parents=True, exist_ok=True)
        dest = (self.user_plugins_dir / parsed.name).resolve()
        try:
            dest.relative_to(self.user_plugins_dir.resolve())
        except ValueError as exc:
            raise ValueError(f"Unsafe plugin destination for {parsed.name!r}") from exc
        if dest.exists() and not overwrite:
            raise ValueError(f"Plugin {parsed.name!r} is already installed (pass overwrite=True to replace).")
        if dest == src:
            return parsed

        _safe_copy_tree(src, dest)
        installed = self.get(parsed.name, include_untrusted=True)
        assert installed is not None
        return installed

    def remove(self, name: str) -> bool:
        valid = validate_extension_name(name, kind="plugin")
        # Remove only user-installed plugins under ~/.rill/plugins, never workspace files
        if not self.user_plugins_dir.is_dir():
            return False
        removed = False
        for entry in list(self.user_plugins_dir.iterdir()):
            if not entry.is_dir():
                continue
            manifest = entry / "plugin.json"
            entry_name = entry.name
            if manifest.is_file():
                try:
                    entry_name = str(json.loads(manifest.read_text(encoding="utf-8")).get("name") or entry.name)
                except (OSError, json.JSONDecodeError, AttributeError):
                    pass
            if entry_name == valid or entry.name == valid:
                shutil.rmtree(entry)
                removed = True
        if removed:
            state = _load_extensions_state(self.home)
            if valid in state["disabled_plugins"]:
                state["disabled_plugins"] = [x for x in state["disabled_plugins"] if x != valid]
                _save_extensions_state(self.home, state)
        return removed

    def collect_active_rules(self) -> list[dict[str, str]]:
        """Read rule Markdown snippets from all active plugins within safe size budgets."""
        rules: list[dict[str, str]] = []
        total_chars = 0
        for plug in self.list_plugins(include_untrusted=False):
            if not plug.active:
                continue
            for rpath_str in plug.rule_files:
                rpath = Path(rpath_str)
                if not rpath.is_file():
                    continue
                content = rpath.read_text(encoding="utf-8", errors="replace").strip()
                if not content:
                    continue
                if len(content) > MAX_RULE_FILE_CHARS:
                    content = content[:MAX_RULE_FILE_CHARS] + "\n... [truncated]"
                remaining = MAX_TOTAL_RULES_CHARS - total_chars
                if remaining <= 0:
                    break
                if len(content) > remaining:
                    content = content[:remaining] + "\n... [truncated]"
                total_chars += len(content)
                rules.append({
                    "plugin": plug.name,
                    "source": plug.source,
                    "file": rpath.name,
                    "path": str(rpath),
                    "content": content,
                })
        return rules

    def render_rules_prompt(self) -> str:
        rules = self.collect_active_rules()
        if not rules:
            return ""
        parts = ["\n\n[Active Plugin Rules]"]
        for item in rules:
            parts.append(f"\n### Plugin `{item['plugin']}` ({item['file']})\n{item['content']}")
        return "\n".join(parts)
