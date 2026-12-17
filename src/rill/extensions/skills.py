"""Skill Discovery & Progressive-Disclosure Registry (`SKILL.md`).

Discovers skills from:
  1. Enabled & trusted declarative Plugins (`source="plugin:<name>"`)
  2. User global directory (`~/.rill/skills/<skill>/SKILL.md`, `source="user"`)
  3. Workspace directory (`<workspace>/.rill/skills/<skill>/SKILL.md`, `source="workspace"`)
     — gated by `TrustStore.is_trusted(workspace, "skills")`.

Startup prompt injection includes ONLY a compact catalog (name, description, file path)
so the agent reads full `SKILL.md` instructions on demand without bloating context.
"""
from __future__ import annotations

import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from rill.config.settings import TrustStore, get_rill_home
from rill.extensions.plugins import (
    PluginRegistry,
    _load_extensions_state,
    _safe_copy_tree,
    _save_extensions_state,
    validate_extension_name,
)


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

    def __init__(self, *, home: Path | None = None, workspace: Path | None = None) -> None:
        self.home = Path(home) if home is not None else get_rill_home()
        self.workspace = Path(workspace).expanduser().resolve() if workspace is not None else None
        self.trust_store = TrustStore(self.home / "trust.json")
        self.plugins = PluginRegistry(home=self.home, workspace=self.workspace)

    @property
    def user_skills_dir(self) -> Path:
        return self.home / "skills"

    def _scan_skills_container(
        self,
        base: Path,
        *,
        source: str,
        trusted: bool,
        disabled: set[str],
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
            enabled = name not in disabled and sdir.name not in disabled
            blocked_reason = ""
            if not trusted:
                blocked_reason = "untrusted_workspace"
            elif not enabled:
                blocked_reason = "disabled"
            found.append(
                SkillInfo(
                    name=name,
                    description=desc,
                    source=source,
                    skill_dir=str(sdir.resolve()),
                    skill_file=str(sfile.resolve()),
                    plugin=plugin_name,
                    enabled=enabled,
                    trusted=trusted,
                    active=trusted and enabled,
                    blocked_reason=blocked_reason,
                )
            )
        return found

    def list_skills(self, *, include_untrusted: bool = True) -> list[SkillInfo]:
        state = _load_extensions_state(self.home)
        disabled = set(state["disabled_skills"])
        by_name: dict[str, SkillInfo] = {}

        # 1. Plugin-provided skills (lowest priority; only from active plugins)
        for plug in self.plugins.list_plugins(include_untrusted=False):
            if not plug.active:
                continue
            for sdir_str in plug.skills_dirs:
                for sk in self._scan_skills_container(
                    Path(sdir_str),
                    source=f"plugin:{plug.name}",
                    trusted=True,
                    disabled=disabled,
                    plugin_name=plug.name,
                ):
                    by_name[sk.name] = sk

        # 2. User global skills (~/.rill/skills)
        for sk in self._scan_skills_container(
            self.user_skills_dir,
            source="user",
            trusted=True,
            disabled=disabled,
        ):
            by_name[sk.name] = sk

        # 3. Workspace skills (<workspace>/.rill/skills) — trust-gated
        if self.workspace is not None:
            ws_dir = self.workspace / ".rill" / "skills"
            ws_trusted = self.trust_store.is_trusted(self.workspace, "skills")
            if ws_trusted or include_untrusted:
                for sk in self._scan_skills_container(
                    ws_dir,
                    source="workspace",
                    trusted=ws_trusted,
                    disabled=disabled,
                ):
                    if sk.trusted or sk.name not in by_name:
                        by_name[sk.name] = sk

        return sorted(by_name.values(), key=lambda x: x.name.lower())

    def get(self, name: str, *, include_untrusted: bool = True) -> SkillInfo | None:
        for sk in self.list_skills(include_untrusted=include_untrusted):
            if sk.name == name:
                return sk
        return None

    def set_enabled(self, name: str, *, enabled: bool) -> SkillInfo:
        sk = self.get(name, include_untrusted=True)
        if sk is None:
            raise KeyError(f"Unknown skill: {name!r}")
        state = _load_extensions_state(self.home)
        disabled = set(state["disabled_skills"])
        if enabled:
            disabled.discard(sk.name)
        else:
            disabled.add(sk.name)
        state["disabled_skills"] = sorted(disabled)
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
        if dest.exists() and not overwrite:
            raise ValueError(f"Skill {name!r} is already installed (pass overwrite=True to replace).")
        if dest != src:
            _safe_copy_tree(src, dest)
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
            state = _load_extensions_state(self.home)
            if valid in state["disabled_skills"]:
                state["disabled_skills"] = [x for x in state["disabled_skills"] if x != valid]
                _save_extensions_state(self.home, state)
        return removed

    def stage_active_skills(self, dest_dir: Path) -> list[dict[str, str]]:
        """Copy active SKILL.md files into a session directory (works identically in Docker & local)."""
        active = [s for s in self.list_skills(include_untrusted=False) if s.active]
        if not active:
            return []
        staged: list[dict[str, str]] = []
        dest_dir.mkdir(parents=True, exist_ok=True)
        for sk in active:
            target_dir = dest_dir / sk.name
            target_dir.mkdir(parents=True, exist_ok=True)
            target_file = target_dir / "SKILL.md"
            shutil.copy2(Path(sk.skill_file), target_file)
            staged.append({
                "name": sk.name,
                "description": sk.description,
                "source": sk.source,
                "staged_rel": f"skills/{sk.name}/SKILL.md",
                "host_file": sk.skill_file,
            })
        return staged

    def render_catalog_prompt(self, *, path_prefix: str | None = None, staged: list[dict[str, str]] | None = None) -> str:
        """Render a compact progressive-disclosure catalog for the system prompt."""
        if staged is not None:
            entries = staged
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
        if not entries:
            return ""
        lines = [
            "\n\n[Available Skills]",
            "If a skill below matches your current task, read its SKILL.md file before following its procedure:",
        ]
        for item in entries:
            if path_prefix and item.get("staged_rel"):
                display_path = f"{path_prefix.rstrip('/')}/{item['staged_rel']}"
            else:
                display_path = item.get("host_file") or item.get("staged_rel") or ""
            desc = item.get("description") or "No description provided."
            lines.append(f"- {item['name']} ({item['source']}): {desc} [file: {display_path}]")
        return "\n".join(lines)
