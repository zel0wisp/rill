"""Skill Discovery & Progressive-Disclosure Registry (`SKILL.md`).

Discovers skills from:
  1. Enabled & trusted declarative Plugins (`source="plugin:<name>"`)
  2. User global directory (`~/.rill/skills/<skill>/SKILL.md`, `source="user"`)
  3. Workspace directory (`<workspace>/.rill/skills/<skill>/SKILL.md`, `source="workspace"`)
     — gated by `TrustStore.is_trusted(workspace, "skills")`.

Source precedence for same-name skills is **user > workspace > plugin**.  A
user-global skill always wins over a workspace skill, even after the workspace
is trusted.  Every shadowed discovery is retained in `conflicts` so callers can
show both the effective version and the alternatives.

Startup prompt injection includes ONLY a compact catalog (name, description, file path)
so the agent reads full `SKILL.md` instructions on demand without bloating context.
"""
from __future__ import annotations

import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from rill.config.settings import TrustStore, get_rill_home
from rill.extensions.plugins import (
    ExtensionConflictError,
    PluginRegistry,
    _atomic_install_tree,
    _env_int,
    _is_disabled_in_state,
    _load_extensions_state,
    _prune_disabled_entries,
    _safe_copy_tree,
    _save_extensions_state,
    _set_disabled_in_state,
    _workspace_key,
    extension_source_priority,
    validate_extension_name,
)

DEFAULT_SKILL_DESCRIPTION_MAX_CHARS = 200
DEFAULT_SKILL_CATALOG_MAX_CHARS = 6000


def parse_skill_markdown(text: str, *, fallback_name: str) -> tuple[str, str, str]:
    """Parse optional YAML-style `---` frontmatter from `SKILL.md` using stdlib only.

    Returns `(name, description, body)`.
    """
    raw = text.lstrip("\ufeff")
    meta: dict[str, str] = {}
    body = raw

    lines = raw.splitlines()
    if lines and lines[0].strip() == "---":
        end_idx = None
        for idx in range(1, min(len(lines), 80)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            for fm_line in lines[1:end_idx]:
                stripped = fm_line.strip()
                if not stripped or stripped.startswith("#") or ":" not in stripped:
                    continue
                key, val = stripped.split(":", 1)
                key = key.strip().lower()
                val = val.strip().strip('"').strip("'")
                if key and val:
                    meta[key] = val
            body = "\n".join(lines[end_idx + 1 :]).strip()

    name = meta.get("name") or fallback_name
    desc = meta.get("description") or ""
    if not desc:
        for line in body.splitlines():
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("```"):
                continue
            desc = s[:200]
            break
    return name, desc, body


@dataclass
class SkillInfo:
    name: str
    description: str
    source: str  # "user" | "workspace" | "plugin:<name>"
    skill_dir: str
    skill_file: str
    plugin: str | None = None
    enabled: bool = True
    trusted: bool = True
    active: bool = True
    blocked_reason: str = ""
    source_priority: int = 0
    effective: bool = True
    shadowed_by: str = ""
    conflicts: list[dict[str, Any]] = field(default_factory=list)

    def to_public_dict(self, *, include_body: bool = False) -> dict[str, Any]:
        d = asdict(self)
        if include_body:
            try:
                d["content"] = Path(self.skill_file).read_text(encoding="utf-8", errors="replace")
            except OSError:
                d["content"] = ""
        return d


class SkillRegistry:
    """Discovers, filters, installs, and renders Skills with progressive disclosure."""

    def __init__(
        self,
        *,
        home: Path | None = None,
        workspace: Path | None = None,
        description_max_chars: int | None = None,
        catalog_max_chars: int | None = None,
    ) -> None:
        self.home = Path(home) if home is not None else get_rill_home()
        self.workspace = Path(workspace).expanduser().resolve() if workspace is not None else None
        self.trust_store = TrustStore(self.home / "trust.json")
        self.plugins = PluginRegistry(home=self.home, workspace=self.workspace)
        self.description_max_chars = (
            int(description_max_chars)
            if description_max_chars is not None
            else _env_int("RILL_SKILL_DESCRIPTION_MAX_CHARS", DEFAULT_SKILL_DESCRIPTION_MAX_CHARS)
        )
        self.catalog_max_chars = (
            int(catalog_max_chars)
            if catalog_max_chars is not None
            else _env_int("RILL_SKILL_CATALOG_MAX_CHARS", DEFAULT_SKILL_CATALOG_MAX_CHARS)
        )

    @property
    def user_skills_dir(self) -> Path:
        return self.home / "skills"

    def _scan_skills_container(
        self,
        base: Path,
        *,
        source: str,
        trusted: bool,
        plugin_name: str | None = None,
    ) -> list[SkillInfo]:
        if not base.is_dir():
            return []
        candidates: list[Path] = []
        direct = base / "SKILL.md"
        if direct.is_file():
            candidates.append(base)
        else:
            for entry in sorted(base.iterdir(), key=lambda p: p.name.lower()):
                if entry.is_dir() and (entry / "SKILL.md").is_file():
                    candidates.append(entry)

        found: list[SkillInfo] = []
        for sdir in candidates:
            sfile = sdir / "SKILL.md"
            try:
                text = sfile.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            raw_name, desc, _body = parse_skill_markdown(text, fallback_name=sdir.name)
            try:
                name = validate_extension_name(raw_name, kind="skill")
            except ValueError:
                name = validate_extension_name(sdir.name, kind="skill")
            found.append(
                SkillInfo(
                    name=name,
                    description=desc,
                    source=source,
                    skill_dir=str(sdir.resolve()),
                    skill_file=str(sfile.resolve()),
                    plugin=plugin_name,
                    enabled=True,
                    trusted=trusted,
                    active=trusted,
                    blocked_reason="" if trusted else "untrusted_workspace",
                    source_priority=extension_source_priority(source),
                )
            )
        return found

    @staticmethod
    def _conflict_record(skill: SkillInfo) -> dict[str, Any]:
        return {
            "name": skill.name,
            "description": skill.description,
            "source": skill.source,
            "source_priority": skill.source_priority,
            "plugin": skill.plugin,
            "skill_dir": skill.skill_dir,
            "skill_file": skill.skill_file,
            "trusted": skill.trusted,
            "enabled": skill.enabled,
            "active": skill.active,
            "effective": skill.effective,
            "blocked_reason": skill.blocked_reason,
        }

    def _discover_skills(self, *, include_untrusted: bool = True) -> list[SkillInfo]:
        state = _load_extensions_state(self.home)
        entries: list[SkillInfo] = []

        # 1. Plugin-provided skills (lowest priority; only from active plugins)
        for plug in self.plugins.list_plugins(include_untrusted=False):
            if not plug.active:
                continue
            for sdir_str in plug.skills_dirs:
                entries.extend(
                    self._scan_skills_container(
                        Path(sdir_str),
                        source=f"plugin:{plug.name}",
                        trusted=True,
                        plugin_name=plug.name,
                    )
                )

        # 2. User global skills (~/.rill/skills)
        entries.extend(
            self._scan_skills_container(
                self.user_skills_dir,
                source="user",
                trusted=True,
            )
        )

        # 3. Workspace skills (<workspace>/.rill/skills) — trust-gated.
        # The user-global source always wins same-name conflicts, even when the
        # workspace is trusted; the shadowed record is retained in `conflicts`.
        if self.workspace is not None:
            ws_dir = self.workspace / ".rill" / "skills"
            ws_trusted = self.trust_store.is_trusted(self.workspace, "skills")
            if ws_trusted or include_untrusted:
                entries.extend(
                    self._scan_skills_container(
                        ws_dir,
                        source="workspace",
                        trusted=ws_trusted,
                    )
                )

        for sk in entries:
            sk.enabled = not _is_disabled_in_state(
                state, "skill", self.workspace, sk.name, sk.source, sk.plugin
            )
            sk.active = bool(sk.trusted and sk.enabled)
            if not sk.trusted:
                sk.blocked_reason = "untrusted_workspace"
            elif not sk.enabled:
                sk.blocked_reason = "disabled"
            else:
                sk.blocked_reason = ""

        by_name: dict[str, list[SkillInfo]] = {}
        for sk in entries:
            by_name.setdefault(sk.name, []).append(sk)
        for group in by_name.values():
            trusted = [sk for sk in group if sk.trusted]
            pool = trusted or group
            winner = sorted(
                pool, key=lambda sk: (-sk.source_priority, sk.source, sk.skill_file)
            )[0]
            for sk in group:
                if sk is winner:
                    sk.effective = True
                    sk.shadowed_by = ""
                    sk.conflicts = [
                        self._conflict_record(other) for other in group if other is not sk
                    ]
                else:
                    sk.effective = False
                    sk.active = False
                    sk.shadowed_by = winner.source
                    sk.conflicts = []
                    if not sk.blocked_reason:
                        sk.blocked_reason = "shadowed"
        return entries

    def list_skills(self, *, include_untrusted: bool = True) -> list[SkillInfo]:
        effective = [
            sk for sk in self._discover_skills(include_untrusted=include_untrusted) if sk.effective
        ]
        return sorted(effective, key=lambda x: x.name.lower())

    def list_skill_entries(self, *, include_untrusted: bool = True) -> list[SkillInfo]:
        entries = self._discover_skills(include_untrusted=include_untrusted)
        return sorted(entries, key=lambda x: (x.name.lower(), -x.source_priority, x.source))

    def get(self, name: str, *, include_untrusted: bool = True) -> SkillInfo | None:
        for sk in self.list_skills(include_untrusted=include_untrusted):
            if sk.name == name:
                return sk
        return None

    def set_enabled(
        self,
        name: str,
        *,
        enabled: bool,
        source: str | None = None,
        global_scope: bool = False,
    ) -> SkillInfo:
        entries = self._discover_skills(include_untrusted=True)
        matches = [
            sk for sk in entries if sk.name == name and (source is None or sk.source == source)
        ]
        if source is None:
            matches = [sk for sk in matches if sk.effective]
        if not matches:
            raise KeyError(f"Unknown skill: {name!r}")
        sk = matches[0]
        state = _load_extensions_state(self.home)
        if global_scope:
            scope_key = "*"
        elif self.workspace is not None:
            scope_key = _workspace_key(self.workspace)
        else:
            scope_key = "*"
        _set_disabled_in_state(
            state, "skill", scope_key, sk.name, sk.source, sk.plugin, not enabled
        )
        _save_extensions_state(self.home, state)
        updated = self.get(sk.name, include_untrusted=True)
        assert updated is not None
        return updated

    def install_from_dir(self, source_dir: Path, *, overwrite: bool = False) -> SkillInfo:
        src = Path(source_dir).expanduser().resolve()
        if not src.is_dir():
            raise ValueError(f"Skill source directory not found: {src}")
        sfile = src / "SKILL.md"
        if not sfile.is_file():
            raise ValueError(f"Missing SKILL.md in {src}")
        raw_name, _desc, _body = parse_skill_markdown(
            sfile.read_text(encoding="utf-8", errors="replace"),
            fallback_name=src.name,
        )
        name = validate_extension_name(raw_name, kind="skill")
        self.user_skills_dir.mkdir(parents=True, exist_ok=True)
        dest = (self.user_skills_dir / name).resolve()
        try:
            dest.relative_to(self.user_skills_dir.resolve())
        except ValueError as exc:
            raise ValueError(f"Unsafe skill destination for {name!r}") from exc
        if dest == src:
            installed = self.get(name, include_untrusted=True)
            if installed is not None:
                return installed
        if dest.exists() and not overwrite:
            raise ExtensionConflictError(
                f"Skill {name!r} is already installed (pass overwrite=True to replace)."
            )
        if dest != src:
            def _validate(tmp: Path) -> None:
                checked_file = tmp / "SKILL.md"
                if not checked_file.is_file():
                    raise ValueError(f"Missing SKILL.md in staged skill {name!r}")
                checked_name, _d, _b = parse_skill_markdown(
                    checked_file.read_text(encoding="utf-8", errors="replace"),
                    fallback_name=tmp.name,
                )
                validate_extension_name(checked_name, kind="skill")

            _atomic_install_tree(src, dest, validator=_validate)
        installed = self.get(name, include_untrusted=True)
        assert installed is not None
        return installed

    def remove(self, name: str) -> bool:
        valid = validate_extension_name(name, kind="skill")
        if not self.user_skills_dir.is_dir():
            return False
        removed = False
        for entry in list(self.user_skills_dir.iterdir()):
            if not entry.is_dir():
                continue
            sfile = entry / "SKILL.md"
            entry_name = entry.name
            if sfile.is_file():
                try:
                    entry_name, _, _ = parse_skill_markdown(
                        sfile.read_text(encoding="utf-8", errors="replace"),
                        fallback_name=entry.name,
                    )
                except OSError:
                    pass
            if entry_name == valid or entry.name == valid:
                shutil.rmtree(entry)
                removed = True
        if removed:
            _prune_disabled_entries(self.home, "skill", valid, source="user")
        return removed

    def stage_active_skills(self, dest_dir: Path) -> list[dict[str, str]]:
        """Copy complete active skill trees into a session directory.

        References, templates, and scripts live beside SKILL.md and must travel
        with it; copying only SKILL.md would break relative links in Docker.
        """
        active = [s for s in self.list_skills(include_untrusted=False) if s.active]
        if not active:
            return []
        staged: list[dict[str, str]] = []
        dest_dir.mkdir(parents=True, exist_ok=True)
        for sk in active:
            target_dir = dest_dir / sk.name
            _safe_copy_tree(Path(sk.skill_dir), target_dir)
            staged.append({
                "name": sk.name,
                "description": sk.description,
                "source": sk.source,
                "staged_rel": f"skills/{sk.name}/SKILL.md",
                "host_file": sk.skill_file,
                "skill_dir": sk.skill_dir,
            })
        return staged

    @staticmethod
    def _clip_description(description: str, limit: int) -> str:
        text = " ".join(str(description or "").split())
        if limit <= 0:
            return ""
        if len(text) <= limit:
            return text
        return text[: max(0, limit - 1)].rstrip() + "…"

    def _catalog_entries(
        self,
        *,
        staged: list[dict[str, str]] | None = None,
        path_prefix: str | None = None,
    ) -> list[dict[str, str]]:
        if staged is not None:
            entries = list(staged)
        else:
            entries = [
                {
                    "name": sk.name,
                    "description": sk.description,
                    "source": sk.source,
                    "host_file": sk.skill_file,
                }
                for sk in self.list_skills(include_untrusted=False)
                if sk.active
            ]
        resolved: list[dict[str, str]] = []
        for item in entries:
            if path_prefix and item.get("staged_rel"):
                display_path = f"{path_prefix.rstrip('/')}/{item['staged_rel']}"
            else:
                display_path = item.get("host_file") or item.get("staged_rel") or ""
            resolved.append({
                "name": str(item.get("name") or ""),
                "source": str(item.get("source") or ""),
                "description": str(item.get("description") or ""),
                "path": display_path,
            })
        return resolved

    def write_catalog(
        self,
        path: Path,
        *,
        staged: list[dict[str, str]] | None = None,
        path_prefix: str | None = None,
    ) -> str:
        """Write the complete skill catalog (all names, descriptions, paths) for on-demand discovery."""
        entries = self._catalog_entries(staged=staged, path_prefix=path_prefix)
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["# Complete Skill Catalog", ""]
        if not entries:
            lines.append("No active skills.")
        for item in entries:
            desc = " ".join(item["description"].split()) or "No description provided."
            lines.append(f"- {item['name']} ({item['source']}): {desc} [file: {item['path']}]")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(path)

    def render_catalog_prompt(
        self,
        *,
        path_prefix: str | None = None,
        staged: list[dict[str, str]] | None = None,
        full_catalog_path: str | None = None,
        stats: dict[str, Any] | None = None,
    ) -> str:
        """Render a budgeted progressive-disclosure catalog for the system prompt.

        Every skill is always discoverable through the complete catalog file
        when descriptions or names exceed the startup budget; descriptions are
        shortened first, then the prompt points at the full catalog instead of
        silently dropping skills.
        """
        entries = self._catalog_entries(staged=staged, path_prefix=path_prefix)
        if not entries:
            if stats is not None:
                stats.update({
                    "total_skills": 0,
                    "listed_skills": 0,
                    "omitted_skills": 0,
                    "prompt_chars": 0,
                    "description_max_chars": self.description_max_chars,
                    "catalog_max_chars": self.catalog_max_chars,
                    "description_truncated": 0,
                    "full_catalog_path": full_catalog_path or "",
                    "mode": "empty",
                })
            return ""
        header = [
            "\n\n[Available Skills]",
            "If a skill below matches your current task, read its SKILL.md file before following its procedure:",
        ]
        truncated_count = 0
        full_lines: list[str] = []
        for item in entries:
            raw_desc = item["description"] or "No description provided."
            desc = self._clip_description(raw_desc, self.description_max_chars)
            if desc != " ".join(raw_desc.split()):
                truncated_count += 1
            full_lines.append(
                f"- {item['name']} ({item['source']}): {desc} [file: {item['path']}]"
            )
        full_text = "\n".join(header + full_lines)
        if len(full_text) <= self.catalog_max_chars:
            if stats is not None:
                stats.update({
                    "total_skills": len(entries),
                    "listed_skills": len(entries),
                    "omitted_skills": 0,
                    "prompt_chars": len(full_text),
                    "description_max_chars": self.description_max_chars,
                    "catalog_max_chars": self.catalog_max_chars,
                    "description_truncated": truncated_count,
                    "full_catalog_path": full_catalog_path or "",
                    "mode": "full",
                })
            return full_text

        compact_lines = [
            f"- {item['name']} ({item['source']}) [file: {item['path']}]" for item in entries
        ]
        footer = (
            f"\nFull catalog ({len(entries)} skills): {full_catalog_path}"
            if full_catalog_path
            else "\nFull descriptions omitted by the startup budget."
        )
        compact_text = "\n".join(header + compact_lines) + footer
        if len(compact_text) <= self.catalog_max_chars or not full_catalog_path:
            # Without a mounted full catalog we still expose every skill name;
            # the runner always supplies full_catalog_path so the normal path
            # strictly honors catalog_max_chars.
            if stats is not None:
                stats.update({
                    "total_skills": len(entries),
                    "listed_skills": len(entries),
                    "omitted_skills": 0,
                    "prompt_chars": len(compact_text),
                    "description_max_chars": self.description_max_chars,
                    "catalog_max_chars": self.catalog_max_chars,
                    "description_truncated": truncated_count,
                    "full_catalog_path": full_catalog_path or "",
                    "mode": "compact",
                })
            return compact_text

        # Budget is still exceeded even without descriptions.  Fill up to the
        # budget with as many names as fit and point at the complete catalog.
        kept = list(header)
        listed = 0
        for line in compact_lines:
            omitted = len(entries) - listed - 1
            trailer = (
                f"\n... {omitted} more skills; full catalog: {full_catalog_path}"
                if omitted > 0
                else footer
            )
            candidate = "\n".join(kept + [line]) + trailer
            if len(candidate) > self.catalog_max_chars:
                break
            kept.append(line)
            listed += 1
        omitted = len(entries) - listed
        result = "\n".join(kept) + (
            f"\n... {omitted} more skills; full catalog: {full_catalog_path}"
            if omitted > 0
            else footer
        )
        if stats is not None:
            stats.update({
                "total_skills": len(entries),
                "listed_skills": listed,
                "omitted_skills": omitted,
                "prompt_chars": len(result),
                "description_max_chars": self.description_max_chars,
                "catalog_max_chars": self.catalog_max_chars,
                "description_truncated": truncated_count,
                "full_catalog_path": full_catalog_path or "",
                "mode": "compact_budgeted",
            })
        return result
