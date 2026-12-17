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

import hashlib
import json
import os
import re
import shutil
import time
import uuid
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

# Source precedence for Skills and Plugins.  The user's explicit global choice
# always wins; a trusted workspace is more specific than plugin bundles.  All
# lower-priority discoveries are retained as conflict records instead of being
# silently discarded.
SOURCE_PRIORITY: dict[str, int] = {"plugin": 1, "workspace": 2, "user": 3}


class ExtensionConflictError(ValueError):
    """Raised when an installation would replace an existing extension without confirmation."""


def extension_source_priority(source: str) -> int:
    normalized = str(source or "").strip().lower()
    if normalized.startswith("plugin:"):
        return SOURCE_PRIORITY["plugin"]
    return SOURCE_PRIORITY.get(normalized, 0)


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _workspace_key(workspace: Path | None) -> str:
    if workspace is None:
        return "*"
    return str(Path(workspace).expanduser().resolve())


def _entry_key(name: str, source: str, plugin: str | None = None) -> str:
    """Stable state key that distinguishes name, source, and owning plugin."""
    return f"{source}|{plugin or ''}|{name}"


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


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def _tree_digest(root: Path) -> dict[str, str]:
    """Return a content-integrity manifest for a copied extension tree."""
    base = root.resolve()
    manifest: dict[str, str] = {}
    for item in sorted(base.rglob("*")):
        rel = item.relative_to(base).as_posix()
        if item.is_file():
            digest = hashlib.sha256()
            with item.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    digest.update(chunk)
            manifest[rel] = digest.hexdigest()
        elif item.is_dir():
            manifest[rel + "/"] = ""
    return manifest


def _atomic_install_tree(
    src_root: Path,
    dst_root: Path,
    *,
    validator: Any,
) -> None:
    """Copy into a sibling temp directory, verify, then swap the destination.

    The previous installation remains in place until both the copy and the
    integrity/validator checks succeed, so a failed update never destroys it.
    """
    src = src_root.resolve()
    dst = dst_root.resolve()
    parent = dst.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp = parent / f".{dst.name}.install-{uuid.uuid4().hex}"
    backup = parent / f".{dst.name}.backup-{uuid.uuid4().hex}"
    try:
        _safe_copy_tree(src, tmp)
        if _tree_digest(src) != _tree_digest(tmp):
            raise ValueError("Extension integrity check failed after copy")
        validator(tmp)
        if dst.exists():
            dst.rename(backup)
        tmp.rename(dst)
    except Exception:
        _remove_path(tmp)
        if backup.exists() and not dst.exists():
            try:
                backup.rename(dst)
            except OSError:
                pass
        raise
    else:
        if backup.exists():
            _remove_path(backup)


def _load_extensions_state(home: Path) -> dict[str, Any]:
    data = _load_json_dict(home / "extensions.json")
    disabled_plugins = data.get("disabled_plugins")
    disabled_skills = data.get("disabled_skills")
    def _norm_scoped(raw: Any) -> dict[str, dict[str, bool]]:
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, bool]] = {}
        for scope, entries in raw.items():
            if isinstance(entries, list):
                out[str(scope)] = {str(x): True for x in entries if isinstance(x, str)}
            elif isinstance(entries, dict):
                bucket = {str(k): bool(v) for k, v in entries.items() if isinstance(v, bool)}
                if bucket:
                    out[str(scope)] = bucket
        return out
    return {
        "version": 2,
        "disabled_plugins": sorted({str(x) for x in disabled_plugins if isinstance(x, str)})
        if isinstance(disabled_plugins, list)
        else [],
        "disabled_skills": sorted({str(x) for x in disabled_skills if isinstance(x, str)})
        if isinstance(disabled_skills, list)
        else [],
        "disabled_scoped_skills": _norm_scoped(data.get("disabled_scoped_skills")),
        "disabled_scoped_plugins": _norm_scoped(data.get("disabled_scoped_plugins")),
    }


def _save_extensions_state(home: Path, state: dict[str, Any]) -> None:
    state["version"] = 2
    _atomic_write_json(home / "extensions.json", state)


def _is_disabled_in_state(
    state: dict[str, Any],
    kind: str,
    workspace: Path | None,
    name: str,
    source: str,
    plugin: str | None = None,
) -> bool:
    entry_key = _entry_key(name, source, plugin)
    scoped = state.get(f"disabled_scoped_{kind}s") or {}
    keys = ([_workspace_key(workspace)] if workspace is not None else []) + ["*"]
    for key in keys:
        bucket = scoped.get(key) or {}
        if entry_key in bucket:
            return bucket[entry_key]
    return name in state.get(f"disabled_{kind}s", [])


def _set_disabled_in_state(
    state: dict[str, Any],
    kind: str,
    workspace_key: str,
    name: str,
    source: str,
    plugin: str | None,
    disabled: bool,
) -> None:
    scoped = state.setdefault(f"disabled_scoped_{kind}s", {})
    bucket = scoped.setdefault(workspace_key, {})
    entry_key = _entry_key(name, source, plugin)
    # Preserve an explicit enable only to override an inherited disable.
    inherited = name in state.get(f"disabled_{kind}s", [])
    if workspace_key != "*":
        inherited = scoped.get("*", {}).get(entry_key, inherited)
    if disabled or inherited:
        bucket[entry_key] = disabled
    else:
        bucket.pop(entry_key, None)
        if not bucket:
            scoped.pop(workspace_key, None)


def _prune_disabled_entries(
    home: Path,
    kind: str,
    name: str,
    *,
    source: str | None = None,
    plugin: str | None = None,
) -> None:
    state = _load_extensions_state(home)
    legacy_key = f"disabled_{kind}s"
    if source is None:
        state[legacy_key] = [x for x in state.get(legacy_key, []) if x != name]
    else:
        # Preserve legacy global disables for other sources; only remove a
        # legacy entry when removing the source that globally disabled it.
        if source == "user":
            state[legacy_key] = [x for x in state.get(legacy_key, []) if x != name]
    scoped_key = f"disabled_scoped_{kind}s"
    scoped = state.get(scoped_key) or {}
    for scope, entries in list(scoped.items()):
        for key in list(entries):
            parts = key.split("|")
            if len(parts) != 3:
                continue
            key_source, key_plugin, key_name = parts
            if key_name != name:
                continue
            if source is not None and key_source != source:
                continue
            if plugin is not None and key_plugin != (plugin or ""):
                continue
            entries.pop(key, None)
        if not entries:
            scoped.pop(scope, None)
    state[scoped_key] = scoped
    _save_extensions_state(home, state)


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
    source_priority: int = 0
    effective: bool = True
    shadowed_by: str = ""
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    rule_specs: list[dict[str, Any]] = field(default_factory=list)

    @property
    def mcp_server_names(self) -> list[str]:
        return sorted(self.mcp_servers.keys())

    @property
    def mcp_server_states(self) -> dict[str, dict[str, bool]]:
        """MCP runtime is intentionally not implemented in PR #12.

        `declared` comes from plugin.json; `enabled` means the declarative
        plugin is active; `callable` is always false until an MCP runtime is
        attached.  Keeping these three states separate prevents UI/docs from
        implying that metadata is already executable.
        """
        return {
            name: {
                "declared": True,
                "enabled": bool(self.active),
                "callable": False,
            }
            for name in self.mcp_server_names
        }

    def to_public_dict(self) -> dict[str, Any]:
        d = asdict(self)
        # Commands, headers and environment values belong only to the local manifest.
        d.pop("mcp_servers")
        d["mcp_server_names"] = self.mcp_server_names
        d["mcp_server_states"] = self.mcp_server_states
        return d


def parse_plugin_manifest(
    plugin_dir: Path, *, source: str, trusted: bool, enabled: bool, fallback_name: str | None = None,
) -> PluginInfo:
    """Parse and validate a declarative `plugin.json` inside `plugin_dir`."""
    manifest_path = plugin_dir / "plugin.json"
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("plugin.json must be a JSON object")

    name = validate_extension_name(str(raw.get("name") or fallback_name or plugin_dir.name), kind="plugin")
    version = str(raw.get("version") or "0.1.0").strip() or "0.1.0"
    description = str(raw.get("description") or "").strip()
    author = str(raw.get("author") or "").strip()

    errors: list[str] = []
    skills_dirs: list[str] = []
    raw_skills = raw.get("skills")
    if raw_skills is None:
        default_skills = plugin_dir / "skills"
        if default_skills.is_dir():
            try:
                skills_dirs.append(str(_resolve_contained(plugin_dir, "skills", label="skills path")))
            except ValueError as exc:
                errors.append(str(exc))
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

    rule_specs: list[dict[str, Any]] = []
    raw_rules = raw.get("rules")
    if raw_rules is None:
        default_rules = plugin_dir / "rules"
        if default_rules.is_dir():
            for md in sorted(default_rules.glob("*.md")):
                if md.is_file():
                    try:
                        resolved = _resolve_contained(plugin_dir, str(md.relative_to(plugin_dir)), label="rule file")
                        rule_specs.append({"path": str(resolved), "kind": "constraint"})
                    except ValueError as exc:
                        errors.append(str(exc))
    elif isinstance(raw_rules, list):
        for entry in raw_rules:
            if isinstance(entry, str):
                rel = entry
                kind = "constraint"
            elif isinstance(entry, dict):
                rel = str(entry.get("path") or entry.get("file") or "")
                kind = str(entry.get("kind") or "constraint").strip().lower()
                if kind not in ("constraint", "guidance"):
                    errors.append(f"rule kind must be 'constraint' or 'guidance', got {kind!r}")
                    continue
            else:
                errors.append("plugin.json `rules` entries must be paths or {path, kind} objects")
                continue
            try:
                resolved = _resolve_contained(plugin_dir, str(rel), label="rule file")
                if resolved.is_file():
                    rule_specs.append({"path": str(resolved), "kind": kind})
                else:
                    errors.append(f"rule file not found: {rel}")
            except ValueError as exc:
                errors.append(str(exc))
    else:
        errors.append("plugin.json `rules` must be a list of relative file paths")
    rule_files = [str(spec["path"]) for spec in rule_specs]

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
        source_priority=extension_source_priority(source),
        rule_specs=rule_specs,
    )


class PluginRegistry:
    """Discovers, validates, enables/disables, and installs declarative plugins."""

    def __init__(
        self,
        *,
        home: Path | None = None,
        workspace: Path | None = None,
        max_rule_file_chars: int | None = None,
        max_total_rules_chars: int | None = None,
    ) -> None:
        self.home = Path(home) if home is not None else get_rill_home()
        self.workspace = Path(workspace).expanduser().resolve() if workspace is not None else None
        self.trust_store = TrustStore(self.home / "trust.json")
        self.max_rule_file_chars = (
            int(max_rule_file_chars)
            if max_rule_file_chars is not None
            else _env_int("RILL_PLUGIN_RULE_MAX_CHARS", MAX_RULE_FILE_CHARS)
        )
        self.max_total_rules_chars = (
            int(max_total_rules_chars)
            if max_total_rules_chars is not None
            else _env_int("RILL_PLUGIN_RULES_TOTAL_MAX_CHARS", MAX_TOTAL_RULES_CHARS)
        )

    @property
    def user_plugins_dir(self) -> Path:
        return self.home / "plugins"

    def _scan_dir(self, base: Path, *, source: str, trusted: bool) -> list[PluginInfo]:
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
            try:
                info = parse_plugin_manifest(entry, source=source, trusted=trusted, enabled=True)
            except Exception as exc:
                info = PluginInfo(
                    name=str(raw_name),
                    version="0.0.0",
                    description="",
                    source=source,
                    root_dir=str(entry.resolve()),
                    manifest_path=str(manifest.resolve()),
                    enabled=True,
                    trusted=trusted,
                    active=False,
                    blocked_reason="invalid_manifest" if trusted else "untrusted_workspace",
                    errors=[str(exc)],
                    source_priority=extension_source_priority(source),
                )
            found.append(info)
        return found

    @staticmethod
    def _conflict_record(plugin: PluginInfo) -> dict[str, Any]:
        return {
            "name": plugin.name,
            "version": plugin.version,
            "source": plugin.source,
            "source_priority": plugin.source_priority,
            "root_dir": plugin.root_dir,
            "trusted": plugin.trusted,
            "enabled": plugin.enabled,
            "active": plugin.active,
            "effective": plugin.effective,
            "blocked_reason": plugin.blocked_reason,
            "errors": list(plugin.errors),
        }

    def _apply_state(self, plug: PluginInfo, state: dict[str, Any]) -> None:
        plug.enabled = not _is_disabled_in_state(
            state, "plugin", self.workspace, plug.name, plug.source
        )
        plug.active = bool(plug.trusted and plug.enabled and not plug.errors)
        if not plug.trusted:
            plug.blocked_reason = "untrusted_workspace"
        elif not plug.enabled:
            plug.blocked_reason = "disabled"
        elif plug.errors:
            plug.blocked_reason = "invalid_manifest"
        else:
            plug.blocked_reason = ""

    def _discover_plugins(self, *, include_untrusted: bool = True) -> list[PluginInfo]:
        state = _load_extensions_state(self.home)
        entries: list[PluginInfo] = []
        for p in self._scan_dir(self.user_plugins_dir, source="user", trusted=True):
            self._apply_state(p, state)
            entries.append(p)

        if self.workspace is not None:
            ws_dir = self.workspace / ".rill" / "plugins"
            ws_trusted = self.trust_store.is_trusted(self.workspace, "plugins")
            if ws_trusted or include_untrusted:
                for p in self._scan_dir(ws_dir, source="workspace", trusted=ws_trusted):
                    self._apply_state(p, state)
                    if include_untrusted or p.trusted:
                        entries.append(p)

        by_name: dict[str, list[PluginInfo]] = {}
        for p in entries:
            by_name.setdefault(p.name, []).append(p)
        for group in by_name.values():
            trusted = [p for p in group if p.trusted]
            pool = trusted or group
            winner = sorted(pool, key=lambda p: (-p.source_priority, p.source, p.root_dir))[0]
            for p in group:
                if p is winner:
                    p.effective = True
                    p.shadowed_by = ""
                    p.conflicts = [self._conflict_record(other) for other in group if other is not p]
                else:
                    p.effective = False
                    p.active = False
                    p.shadowed_by = winner.source
                    p.conflicts = []
                    if not p.blocked_reason:
                        p.blocked_reason = "shadowed"
        return entries

    def list_plugins(self, *, include_untrusted: bool = True) -> list[PluginInfo]:
        effective = [
            p for p in self._discover_plugins(include_untrusted=include_untrusted) if p.effective
        ]
        return sorted(effective, key=lambda x: x.name.lower())

    def list_plugin_entries(self, *, include_untrusted: bool = True) -> list[PluginInfo]:
        entries = self._discover_plugins(include_untrusted=include_untrusted)
        return sorted(entries, key=lambda x: (x.name.lower(), -x.source_priority, x.source))

    def get(self, name: str, *, include_untrusted: bool = True) -> PluginInfo | None:
        for p in self.list_plugins(include_untrusted=include_untrusted):
            if p.name == name:
                return p
        return None

    def set_enabled(
        self,
        name: str,
        *,
        enabled: bool,
        source: str | None = None,
        global_scope: bool = False,
    ) -> PluginInfo:
        entries = self._discover_plugins(include_untrusted=True)
        matches = [p for p in entries if p.name == name and (source is None or p.source == source)]
        if source is None:
            matches = [p for p in matches if p.effective]
        if not matches:
            raise KeyError(f"Unknown plugin: {name!r}")
        plug = matches[0]
        state = _load_extensions_state(self.home)
        if global_scope:
            scope_key = "*"
        elif self.workspace is not None:
            scope_key = _workspace_key(self.workspace)
        else:
            scope_key = "*"
        _set_disabled_in_state(
            state, "plugin", scope_key, plug.name, plug.source, None, not enabled
        )
        _save_extensions_state(self.home, state)
        return next(p for p in self.list_plugin_entries() if p.root_dir == plug.root_dir and p.source == plug.source)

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
            raise ExtensionConflictError(
                f"Plugin {parsed.name!r} is already installed (pass overwrite=True to replace)."
            )
        if dest == src:
            return parsed

        def _validate(tmp: Path) -> None:
            checked = parse_plugin_manifest(tmp, source="user", trusted=True, enabled=True, fallback_name=parsed.name)
            if checked.errors:
                raise ValueError("Invalid plugin manifest: " + "; ".join(checked.errors))

        _atomic_install_tree(src, dest, validator=_validate)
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
            _prune_disabled_entries(self.home, "plugin", valid, source="user")
        return removed

    def _evaluate_rules(self, plugins: list[PluginInfo] | None = None) -> list[dict[str, Any]]:
        """Return a complete, observable rule-injection report.

        Only `constraint` rules are eligible for the always-on system prompt.
        `guidance` rules are intentionally excluded: non-essential operational
        advice belongs in an on-demand Skill, not in every request.
        """
        rules: list[dict[str, Any]] = []
        total_chars = 0
        if plugins is None:
            plugins = self.list_plugins(include_untrusted=False)
        plugins = sorted(
            [p for p in plugins if p.active],
            key=lambda p: (-p.source_priority, p.name),
        )
        for plug in plugins:
            specs = plug.rule_specs or [
                {"path": p, "kind": "constraint"} for p in plug.rule_files
            ]
            for spec in specs:
                rpath_str = str(spec.get("path") or "")
                kind = str(spec.get("kind") or "constraint")
                rpath = Path(rpath_str)
                record: dict[str, Any] = {
                    "plugin": plug.name,
                    "source": plug.source,
                    "source_priority": plug.source_priority,
                    "file": rpath.name,
                    "path": str(rpath),
                    "kind": kind,
                    "original_chars": 0,
                    "injected_chars": 0,
                    "truncated": False,
                    "included": False,
                    "reason": "",
                }
                if not rpath.is_file():
                    record["reason"] = "missing_file"
                    rules.append(record)
                    continue
                content = rpath.read_text(encoding="utf-8", errors="replace").strip()
                if not content:
                    record["reason"] = "empty"
                    rules.append(record)
                    continue
                record["original_chars"] = len(content)
                if kind != "constraint":
                    record["reason"] = "guidance_not_injected"
                    rules.append(record)
                    continue
                prefix = "" if total_chars else "\n\n[Active Plugin Rules]"
                prefix += f"\n\n### Plugin `{plug.name}` ({rpath.name})\n"
                remaining = self.max_total_rules_chars - total_chars - len(prefix)
                budget = min(remaining, self.max_rule_file_chars)
                if budget <= 0:
                    record["reason"] = "total_budget_exhausted"
                    rules.append(record)
                    continue
                if len(content) > budget:
                    suffix = "\n... [truncated]"
                    content = content[:budget - len(suffix)] + suffix if budget > len(suffix) else content[:budget]
                    record["truncated"] = True
                    record["reason"] = "file_limit" if budget < remaining else "total_limit"
                total_chars += len(prefix) + len(content)
                record["prefix"] = prefix
                record["injected_chars"] = len(content)
                record["included"] = True
                record["content"] = content
                rules.append(record)
        return rules

    def collect_active_rules(self) -> list[dict[str, Any]]:
        """Read injectable constraint rules from active plugins within safe size budgets."""
        return [r for r in self._evaluate_rules() if r.get("included")]

    def prepare_rules(self, plugins: list[PluginInfo] | None = None) -> tuple[str, dict[str, Any]]:
        all_rules = self._evaluate_rules(plugins)
        prompt = "".join(r["prefix"] + r["content"] for r in all_rules if r["included"])
        public = [
            {k: v for k, v in rule.items() if k not in ("prefix", "content")}
            for rule in all_rules
        ]
        return prompt, {
            "budget_chars": self.max_total_rules_chars,
            "per_file_budget_chars": self.max_rule_file_chars,
            "total_injected_chars": len(prompt),
            "included_count": sum(1 for r in all_rules if r.get("included")),
            "truncated_count": sum(1 for r in all_rules if r.get("truncated")),
            "guidance_skipped_count": sum(
                1 for r in all_rules if r.get("reason") == "guidance_not_injected"
            ),
            "rules": public,
        }

    def rules_report(self, plugins: list[PluginInfo] | None = None) -> dict[str, Any]:
        return self.prepare_rules(plugins)[1]

    def render_rules_prompt(self) -> str:
        return self.prepare_rules()[0]
