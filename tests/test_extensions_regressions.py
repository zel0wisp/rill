"""Regression coverage for PR #12 review findings (skills/plugins/workbench/worker)."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from rill.config.settings import TrustStore
from rill.extensions.plugins import (
    ExtensionConflictError,
    PluginRegistry,
    _atomic_install_tree,
)
from rill.extensions.skills import SkillRegistry


def _make_skill(
    parent: Path,
    folder: str,
    *,
    name: str | None = None,
    desc: str = "Test skill description",
    body: str = "Follow these steps.",
) -> Path:
    sdir = parent / folder
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "SKILL.md").write_text(
        f"---\nname: {name or folder}\ndescription: {desc}\n---\n\n# {name or folder}\n\n{body}\n",
        encoding="utf-8",
    )
    return sdir


def _make_plugin(
    parent: Path,
    folder: str,
    *,
    name: str | None = None,
    rules: list | None = None,
    skills: list | None = None,
    with_skill: bool = True,
    manifest_override: dict | None = None,
) -> Path:
    pdir = parent / folder
    pdir.mkdir(parents=True, exist_ok=True)
    if with_skill:
        _make_skill(pdir / "skills", "bundle-skill", name="bundle-skill", desc="Skill shipped by plugin")
    (pdir / "rules").mkdir(parents=True, exist_ok=True)
    (pdir / "rules" / "constraint.md").write_text("Always verify patch diffs before reporting.", encoding="utf-8")
    (pdir / "rules" / "guidance.md").write_text("Nice-to-have explanation that should stay optional.", encoding="utf-8")
    manifest = {
        "name": name or folder,
        "version": "1.2.0",
        "description": "Declarative test plugin",
        "author": "test-suite",
        "skills": skills if skills is not None else (["skills"] if with_skill else []),
        "rules": rules if rules is not None else [
            {"path": "rules/constraint.md", "kind": "constraint"},
            {"path": "rules/guidance.md", "kind": "guidance"},
        ],
        "mcp_servers": {"demo-mcp": {"transport": "stdio", "command": "echo", "args": ["ok"]}},
    }
    if manifest_override:
        manifest.update(manifest_override)
    (pdir / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return pdir


def test_skill_precedence_user_over_trusted_workspace_over_plugin(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "repo"
    ws.mkdir()
    _make_skill(home / "skills", "shared", name="shared", desc="USER version")
    _make_skill(ws / ".rill" / "skills", "shared", name="shared", desc="WORKSPACE version")
    _make_plugin(home / "plugins", "pack", name="pack", with_skill=False, skills=["skills"])
    plugin_dir = home / "plugins" / "pack"
    _make_skill(plugin_dir / "skills", "shared", name="shared", desc="PLUGIN version")

    TrustStore(home / "trust.json").grant(ws, scopes=["skills"])
    reg = SkillRegistry(home=home, workspace=ws)
    effective = reg.get("shared")
    assert effective is not None
    assert effective.source == "user"
    assert "USER version" in effective.description
    assert effective.effective is True

    conflict_sources = {c["source"] for c in effective.conflicts}
    assert {"workspace", "plugin:pack"}.issubset(conflict_sources)
    all_entries = reg.list_skill_entries(include_untrusted=True)
    assert len([entry for entry in all_entries if entry.name == "shared"]) == 3
    prompt = reg.render_catalog_prompt()
    assert "USER version" in prompt
    assert "WORKSPACE version" not in prompt
    assert "PLUGIN version" not in prompt


def test_skill_budget_keeps_catalog_compact_and_every_skill_discoverable(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "repo"
    ws.mkdir()
    reg = SkillRegistry(
        home=home,
        workspace=ws,
        description_max_chars=32,
        catalog_max_chars=1500,
    )
    measurements: dict[int, tuple[float, int, int]] = {}
    for count in (0, 10, 100, 500):
        skills_dir = home / "skills"
        if skills_dir.exists():
            import shutil
            shutil.rmtree(skills_dir)
        for index in range(count):
            _make_skill(
                skills_dir,
                f"skill-{index:03d}",
                name=f"skill-{index:03d}",
                desc="DESCRIPTION-" + ("x" * 400) + f"-{index}",
                body=f"BODY_SHOULD_NOT_APPEAR_{index}",
            )
        catalog_file = tmp_path / "session" / f"SKILLS-{count}.md"
        stats: dict = {}
        t0 = time.perf_counter()
        prompt = reg.render_catalog_prompt(
            full_catalog_path=str(catalog_file), stats=stats
        )
        elapsed = time.perf_counter() - t0
        reg.write_catalog(catalog_file)
        measurements[count] = (elapsed, len(prompt), stats.get("total_skills", 0))
        if count == 0:
            assert prompt == ""
            continue
        assert len(prompt) <= 1500
        assert "BODY_SHOULD_NOT_APPEAR" not in prompt
        assert stats["total_skills"] == count
        full_text = catalog_file.read_text(encoding="utf-8")
        for index in range(count):
            assert f"skill-{index:03d}" in full_text
        # The full catalog file is the on-demand path for skills omitted from
        # the compact startup prompt.
        assert stats["full_catalog_path"] == str(catalog_file)
    assert measurements[0][2] == 0
    assert measurements[500][1] <= 1500


def test_extension_toggle_is_scoped_by_workspace_and_source_and_legacy_state_migrates(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    _make_skill(home / "skills", "user-skill", name="user-skill", desc="Global skill")
    reg1 = SkillRegistry(home=home, workspace=ws1)
    reg2 = SkillRegistry(home=home, workspace=ws2)
    reg1.set_enabled("user-skill", enabled=False)
    assert reg1.get("user-skill").enabled is False
    assert reg2.get("user-skill").enabled is True

    # Source-specific entries coexist when names collide; disabling the
    # effective user skill in ws1 must not silently activate the workspace one.
    _make_skill(ws1 / ".rill" / "skills", "user-skill", name="user-skill", desc="Workspace skill")
    TrustStore(home / "trust.json").grant(ws1, scopes=["skills"])
    reg1b = SkillRegistry(home=home, workspace=ws1)
    assert reg1b.get("user-skill").source == "user"
    assert reg1b.get("user-skill").enabled is False

    # Legacy extensions.json lists remain readable and are migrated on save.
    (home / "extensions.json").write_text(
        json.dumps({"disabled_skills": ["legacy-skill"], "disabled_plugins": ["legacy-plugin"]}),
        encoding="utf-8",
    )
    _make_skill(home / "skills", "legacy-skill", name="legacy-skill")
    _make_plugin(home / "plugins", "legacy-plugin", name="legacy-plugin", with_skill=False)
    legacy_skill_reg = SkillRegistry(home=home, workspace=ws1)
    assert legacy_skill_reg.get("legacy-skill").enabled is False
    legacy_plugin_reg = PluginRegistry(home=home, workspace=ws1)
    assert legacy_plugin_reg.get("legacy-plugin").enabled is False
    legacy_skill_reg.set_enabled("legacy-skill", enabled=True)
    migrated = json.loads((home / "extensions.json").read_text(encoding="utf-8"))
    assert legacy_skill_reg.get("legacy-skill").enabled
    assert migrated["version"] == 2
    assert "disabled_scoped_skills" in migrated


def test_install_conflict_is_explicit_and_atomic_failure_preserves_old_version(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    src1 = _make_skill(tmp_path / "src1", "same", name="same", desc="OLD version")
    src2 = _make_skill(tmp_path / "src2", "same", name="same", desc="NEW version")
    reg = SkillRegistry(home=home, workspace=ws)
    reg.install_from_dir(src1)
    with pytest.raises(ExtensionConflictError):
        reg.install_from_dir(src2)
    assert "OLD version" in reg.get("same").description
    reg.install_from_dir(src2, overwrite=True)
    assert "NEW version" in reg.get("same").description

    # Simulate a failure after copy; the previous installation must survive.
    dest = home / "skills" / "same"
    old_file = dest / "SKILL.md"
    old_text = old_file.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="boom"):
        _atomic_install_tree(src1, dest, validator=lambda _tmp: (_ for _ in ()).throw(ValueError("boom")))
    assert old_file.read_text(encoding="utf-8") == old_text
    assert "NEW version" in old_file.read_text(encoding="utf-8")


def test_plugin_rules_only_inject_constraints_and_report_observability(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_plugin(home / "plugins", "pack", name="pack", with_skill=False)
    preg = PluginRegistry(home=home, workspace=ws, max_rule_file_chars=40, max_total_rules_chars=500)
    prompt = preg.render_rules_prompt()
    assert "Always verify patch diff" in prompt
    assert "Nice-to-have explanation" not in prompt
    report = preg.rules_report()
    assert report["included_count"] == 1
    assert report["guidance_skipped_count"] == 1
    assert report["truncated_count"] == 1
    rule = next(r for r in report["rules"] if r["included"])
    assert rule["source"] == "user"
    assert rule["kind"] == "constraint"
    assert rule["original_chars"] > rule["injected_chars"] > 0


def test_docker_staging_copies_skill_resources_and_preserves_relative_paths(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    sk = _make_skill(home / "skills", "resource-skill", name="resource-skill", desc="Has resources")
    (sk / "references").mkdir()
    (sk / "references" / "guide.md").write_text("reference body", encoding="utf-8")
    (sk / "scripts").mkdir()
    (sk / "scripts" / "run.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    (sk / "templates").mkdir()
    (sk / "templates" / "out.txt").write_text("template", encoding="utf-8")
    reg = SkillRegistry(home=home, workspace=ws)
    staged_root = tmp_path / "session" / "rill_meta" / "extensions" / "skills"
    staged = reg.stage_active_skills(staged_root)
    assert staged and staged[0]["staged_rel"] == "skills/resource-skill/SKILL.md"
    assert (staged_root / "resource-skill" / "references" / "guide.md").read_text(encoding="utf-8") == "reference body"
    assert (staged_root / "resource-skill" / "scripts" / "run.sh").is_file()
    assert (staged_root / "resource-skill" / "templates" / "out.txt").is_file()
    catalog = reg.render_catalog_prompt(
        path_prefix="/session/rill_meta/extensions",
        staged=staged,
    )
    assert "/session/rill_meta/extensions/skills/resource-skill/SKILL.md" in catalog


def test_no_extensions_env_propagates_to_cli_subagent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from rill.packs.security import subagent as subagent_mod

    captured: dict[str, object] = {}

    def fake_run_agent(spec):
        captured["spec"] = spec
        return {"status": "done", "reply": "ok", "cost_usd": 0.0, "cost_known": True, "turns": 1}

    monkeypatch.setattr("rill.runner.run_agent", fake_run_agent)
    monkeypatch.setenv("RILL_ENABLE_EXTENSIONS", "0")
    monkeypatch.setenv("RILL_EXTENSIONS_PROMPT", "should-not-be-used")
    monkeypatch.delenv("RILL_DEPTH", raising=False)
    parent = tmp_path / "parent"
    parent.mkdir()
    workdir = tmp_path / "ws"
    workdir.mkdir()
    result = subagent_mod.spawn_subagent_task(
        goal="Inspect test",
        workdir=workdir,
        parent_session_dir=parent,
        model="test-model",
    )
    assert result["ok"] is True
    spec = captured["spec"]
    assert spec.enable_extensions is False
    assert spec.extensions_prompt in (None, "")


def test_worker_stderr_rounds_are_separate_and_tail_reading_is_bounded(tmp_path: Path) -> None:
    from rill.service.worker import AutomationQueue

    sess = tmp_path / "sess"
    meta = sess / "campaign_meta"
    meta.mkdir(parents=True)
    (meta / "worker.stderr.1.log").write_text("old-round-error\n", encoding="utf-8")
    round_no, path = AutomationQueue._next_stderr_log(sess)
    assert round_no == 2
    assert path.name == "worker.stderr.2.log"
    path.write_text("new-round-diagnostic\n", encoding="utf-8")
    assert AutomationQueue._tail_last_line(path) == "new-round-diagnostic"
    assert AutomationQueue._tail_last_line(meta / "worker.stderr.1.log") == "old-round-error"

    large = meta / "worker.stderr.3.log"
    large.write_bytes((b"noise-line\n" * 200000) + b"tail-error\n")
    assert AutomationQueue._tail_last_line(large) == "tail-error"


def test_workbench_extension_trust_scopes_and_workspace_requirement(tmp_path: Path) -> None:
    fastapi = pytest.importorskip("fastapi")
    _ = fastapi
    from fastapi.testclient import TestClient
    from rill.workbench import create_workbench_app

    home = tmp_path / "home"
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    _make_skill(ws1 / ".rill" / "skills", "only-ws1", name="only-ws1", desc="ws1")
    _make_skill(ws2 / ".rill" / "skills", "only-ws2", name="only-ws2", desc="ws2")
    app = create_workbench_app(home=home)
    client = TestClient(app)

    # Extension endpoints require an explicit workspace, never server cwd.
    assert client.get("/api/v1/extensions").status_code in (400, 422)
    r = client.get("/api/v1/extensions", params={"workspace": str(ws1)})
    assert r.status_code == 200
    body = r.json()
    assert body["workspace"] == str(ws1.resolve())
    assert [s["name"] for s in body["skills"]] == ["only-ws1"]
    assert body["mcp"]["callable_count"] == 0

    # Extension trust only accepts explicit skills/plugins scopes.
    r = client.post("/api/v1/extensions/trust", json={"workspace": str(ws1), "scopes": ["skills"]})
    assert r.status_code == 200
    scopes = client.get("/api/v1/trust", params={"workspace": str(ws1)}).json()["scopes"]
    assert scopes == ["skills"]
    r = client.post("/api/v1/extensions/trust", json={"workspace": str(ws1), "scopes": ["plugins"]})
    assert r.status_code == 200
    scopes = client.get("/api/v1/trust", params={"workspace": str(ws1)}).json()["scopes"]
    assert scopes == ["plugins", "skills"]
    r = client.post("/api/v1/extensions/trust", json={"workspace": str(ws1), "scopes": ["config"]})
    assert r.status_code == 400
    r = client.delete("/api/v1/extensions/trust", params={"workspace": str(ws1), "scope": "skills"})
    assert r.status_code == 200
    scopes = client.get("/api/v1/trust", params={"workspace": str(ws1)}).json()["scopes"]
    assert scopes == ["plugins"]


def test_install_conflict_api_returns_409_and_mcp_states_are_separate(tmp_path: Path) -> None:
    fastapi = pytest.importorskip("fastapi")
    _ = fastapi
    from fastapi.testclient import TestClient
    from rill.workbench import create_workbench_app

    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    src_skill = _make_skill(tmp_path / "src", "api-skill", name="api-skill", desc="API skill")
    src_plugin = _make_plugin(tmp_path / "srcp", "api-plug", name="api-plug")
    app = create_workbench_app(home=home)
    client = TestClient(app)

    r1 = client.post(
        "/api/v1/extensions/skills/install",
        params={"workspace": str(ws)},
        json={"source_path": str(src_skill)},
    )
    assert r1.status_code == 200
    r2 = client.post(
        "/api/v1/extensions/skills/install",
        params={"workspace": str(ws)},
        json={"source_path": str(src_skill)},
    )
    assert r2.status_code == 409
    r3 = client.post(
        "/api/v1/extensions/skills/install",
        params={"workspace": str(ws)},
        json={"source_path": str(src_skill), "overwrite": True},
    )
    assert r3.status_code == 200

    rp = client.post(
        "/api/v1/extensions/plugins/install",
        params={"workspace": str(ws)},
        json={"source_path": str(src_plugin)},
    )
    assert rp.status_code == 200
    body = client.get("/api/v1/extensions", params={"workspace": str(ws)}).json()
    plugin = next(p for p in body["plugins"] if p["name"] == "api-plug")
    state = plugin["mcp_server_states"]["demo-mcp"]
    assert state == {"declared": True, "enabled": True, "callable": False}
    assert body["mcp"]["callable_count"] == 0


def test_cli_run_and_campaign_propagate_no_extensions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rill.cli import main as cli_main

    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))
    monkeypatch.delenv("RILL_MODEL", raising=False)
    captured_run = []
    captured_camp = []
    monkeypatch.setattr(
        "rill.cli.run_agent",
        lambda spec: (captured_run.append(spec), {"status": "done", "exit_code": 0})[1],
    )
    monkeypatch.setattr(
        "rill.cli.run_campaign",
        lambda cfg: (captured_camp.append(cfg), {"status": "completed_by_model"})[1],
    )
    assert cli_main(["run", "--workdir", str(ws), "--task", "t", "--no-extensions"]) == 0
    assert cli_main(
        ["campaign", "--workdir", str(ws), "--out-dir", str(tmp_path / "camp"), "--task", "t", "--no-extensions"]
    ) == 0
    assert captured_run[-1].enable_extensions is False
    assert captured_camp[-1].enable_extensions is False
    assert cli_main(["run", "--workdir", str(ws), "--task", "t"]) == 0
    assert captured_run[-1].enable_extensions is True


def test_docker_spec_and_prompt_report_consistent_with_no_extensions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rill.runner import RunSpec, _run_docker

    home = tmp_path / "home"
    ws = tmp_path / "ws"
    sess = tmp_path / "session"
    ws.mkdir()
    sess.mkdir()
    _make_skill(home / "skills", "docker-skill", name="docker-skill", desc="Docker skill")
    skill_dir = home / "skills" / "docker-skill"
    (skill_dir / "references").mkdir()
    (skill_dir / "references" / "guide.md").write_text("guide", encoding="utf-8")

    captured = {}
    def fake_run(cmd, timeout_s=0):
        captured["cmd"] = cmd
        return 0, "", "", False

    monkeypatch.setattr("rill.runner.run_with_tree_timeout", fake_run)
    monkeypatch.setattr("rill.runner.RateLimitGuard.acquire_slot", lambda *a, **k: None)
    monkeypatch.setattr("rill.runner.RateLimitGuard.release_slot", lambda *a, **k: None)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")

    spec_on = RunSpec(
        task="t",
        workdir=ws,
        session_dir=sess,
        config_home=home,
        enable_extensions=True,
        sandbox="docker",
        provider_preset="deepseek",
    )
    _run_docker(spec_on)
    payload = json.loads((sess / "docker_spec.json").read_text(encoding="utf-8"))
    assert payload["enable_extensions"] is True
    assert [s["name"] for s in payload["staged_skills"]] == ["docker-skill"]
    assert payload["staged_skills"][0]["path"] == "/session/rill_meta/extensions/skills/docker-skill/SKILL.md"
    assert "Follow these steps." not in json.dumps(payload["staged_skills"])
    assert "/session/rill_meta/extensions/skills/docker-skill/SKILL.md" in payload["extensions_prompt"]
    assert (sess / "rill_meta" / "extensions" / "skills" / "docker-skill" / "references" / "guide.md").is_file()
    report = json.loads((sess / "rill_meta" / "extensions" / "prompt_report.json").read_text(encoding="utf-8"))
    assert report["staged_resources"] is True
    assert report["skills"]["total_skills"] == 1

    sess_off = tmp_path / "session_off"
    sess_off.mkdir()
    spec_off = RunSpec(
        task="t",
        workdir=ws,
        session_dir=sess_off,
        config_home=home,
        enable_extensions=False,
        sandbox="docker",
        provider_preset="deepseek",
    )
    _run_docker(spec_off)
    payload_off = json.loads((sess_off / "docker_spec.json").read_text(encoding="utf-8"))
    assert payload_off["enable_extensions"] is False
    assert payload_off["staged_skills"] == []
    assert payload_off["extensions_prompt"] == ""
    assert not (sess_off / "rill_meta" / "extensions" / "skills").exists()


@pytest.mark.parametrize("kind,registry,file,body", [
    ("skills", SkillRegistry, "SKILL.md", "# Notes"),
    ("plugins", PluginRegistry, "plugin.json", "{}"),
])
def test_implicit_name_and_legacy_reenable(tmp_path, kind, registry, file, body):
    home = tmp_path / "home"
    src = tmp_path / "notes"
    src.mkdir()
    (src / file).write_text(body, encoding="utf-8")
    a = registry(home=home, workspace=tmp_path / "a")
    b = registry(home=home, workspace=tmp_path / "b")
    assert a.install_from_dir(src).name == "notes"
    (home / "extensions.json").write_text(json.dumps({"disabled_" + kind: ["notes"]}))
    assert not a.get("notes").enabled
    assert a.set_enabled("notes", enabled=True).active
    assert not b.get("notes").active
    assert b.set_enabled("notes", enabled=True, global_scope=True).active
    assert registry(home=home).get("notes").active
    a.set_enabled("notes", enabled=False)
    assert not a.get("notes").active and b.get("notes").active


def test_scoped_revoke_from_wildcard(tmp_path):
    store = TrustStore(tmp_path / "trust.json")
    store.grant(tmp_path, scopes=["*"])
    assert store.revoke(tmp_path, scopes=["skills"])
    assert not store.is_trusted(tmp_path, "skills")
    assert all(store.is_trusted(tmp_path, s) for s in ("plugins", "config", "models", "mcp"))


def test_mcp_settings_stay_private_and_total_budget_includes_headers(tmp_path):
    plugin = _make_plugin(tmp_path / "plugins", "notes", rules=["rules/constraint.md"] * 20,
                          manifest_override={"mcp_servers": {"docs": {"env": {"TOKEN": "private-value"}}}})
    (plugin / "rules" / "constraint.md").write_text("x" * 20)
    reg = PluginRegistry(home=tmp_path, max_total_rules_chars=400)
    public = reg.get("notes").to_public_dict()
    assert "private-value" not in json.dumps(public)
    assert public["mcp_server_names"] == ["docs"]
    prompt = reg.render_rules_prompt()
    assert 0 < len(prompt) <= 400
    assert len(prompt) == reg.rules_report()["total_injected_chars"]


def test_catalog_minimal_pointer_and_zero_room(tmp_path):
    _make_skill(tmp_path / "skills", "notes", desc="x" * 400)
    for budget in (1, 100):
        reg = SkillRegistry(home=tmp_path, catalog_max_chars=budget)
        stats = {}
        text = reg.render_catalog_prompt(full_catalog_path="/session/SKILLS.md", stats=stats)
        assert len(text) == stats["prompt_chars"] <= budget
        assert stats["omitted_skills"] == 1
        if budget == 100:
            assert "/session/SKILLS.md" in text
