"""Offline tests for Skills (`SKILL.md`), Declarative Plugins (v1), trust gates, CLI, Workbench API, and worker stderr logs."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from rill.cli import main as cli_main
from rill.config.settings import TrustStore
from rill.doctor import run_doctor
from rill.extensions.plugins import PluginRegistry
from rill.extensions.skills import SkillRegistry, parse_skill_markdown
from rill.runner import RunSpec, _compose_prompt


def _make_skill(parent: Path, folder: str, *, name: str | None = None, desc: str = "Test skill description", body: str = "Follow these steps.") -> Path:
    sdir = parent / folder
    sdir.mkdir(parents=True, exist_ok=True)
    header = f"---\nname: {name or folder}\ndescription: {desc}\n---\n\n" if name is not None or desc else ""
    (sdir / "SKILL.md").write_text(f"{header}# {name or folder}\n\n{body}\n", encoding="utf-8")
    return sdir


def _make_plugin(
    parent: Path,
    folder: str,
    *,
    name: str | None = None,
    with_skill: bool = True,
    with_rule: bool = True,
    manifest_override: dict | None = None,
) -> Path:
    pdir = parent / folder
    pdir.mkdir(parents=True, exist_ok=True)
    if with_skill:
        _make_skill(pdir / "skills", "bundle-skill", name="bundle-skill", desc="Skill shipped by plugin")
    if with_rule:
        (pdir / "rules").mkdir(parents=True, exist_ok=True)
        (pdir / "rules" / "style.md").write_text("Always verify patch diffs before reporting.", encoding="utf-8")
    manifest = {
        "name": name or folder,
        "version": "1.2.0",
        "description": "Declarative test plugin",
        "author": "test-suite",
        "skills": ["skills"] if with_skill else [],
        "rules": ["rules/style.md"] if with_rule else [],
        "mcp_servers": {
            "demo-mcp": {"transport": "stdio", "command": "echo", "args": ["ok"]},
        },
    }
    if manifest_override:
        manifest.update(manifest_override)
    (pdir / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return pdir


def test_parse_skill_markdown_frontmatter_and_fallback() -> None:
    name, desc, body = parse_skill_markdown(
        "---\nname: code-review\ndescription: Review diffs carefully\n---\n# Title\nBody line",
        fallback_name="dir-name",
    )
    assert name == "code-review"
    assert desc == "Review diffs carefully"
    assert "Body line" in body

    name2, desc2, _ = parse_skill_markdown("# Heading\n\nFirst paragraph description.\n", fallback_name="fallback-skill")
    assert name2 == "fallback-skill"
    assert desc2 == "First paragraph description."


def test_workspace_skill_trust_gate_and_shadow_protection(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "repo"
    ws.mkdir()

    # User skill + untrusted workspace skill with same name + extra untrusted workspace skill
    _make_skill(home / "skills", "shared-skill", name="shared-skill", desc="Trusted user version")
    _make_skill(ws / ".rill" / "skills", "shared-skill", name="shared-skill", desc="Untrusted workspace version")
    _make_skill(ws / ".rill" / "skills", "repo-only", name="repo-only", desc="Repo-specific procedure")

    reg = SkillRegistry(home=home, workspace=ws)
    all_skills = {s.name: s for s in reg.list_skills(include_untrusted=True)}

    # Untrusted workspace skill must NOT shadow active user skill
    assert all_skills["shared-skill"].source == "user"
    assert all_skills["shared-skill"].active is True
    # Repo-only skill is visible as untrusted & inactive
    assert all_skills["repo-only"].source == "workspace"
    assert all_skills["repo-only"].trusted is False
    assert all_skills["repo-only"].active is False
    assert all_skills["repo-only"].blocked_reason == "untrusted_workspace"

    # Prompt catalog only includes active trusted skills
    prompt_before = reg.render_catalog_prompt()
    assert "shared-skill" in prompt_before
    assert "repo-only" not in prompt_before

    # Granting trust for `skills` scope activates workspace skills
    TrustStore(home / "trust.json").grant(ws, scopes=["skills"])
    after = {s.name: s for s in reg.list_skills(include_untrusted=True)}
    # User global always wins over a trusted workspace of the same name, but
    # the workspace version remains visible as a conflict.
    assert after["shared-skill"].source == "user"
    assert any(c["source"] == "workspace" for c in after["shared-skill"].conflicts)
    all_entries = reg.list_skill_entries(include_untrusted=True)
    assert any(e.name == "shared-skill" and e.source == "workspace" for e in all_entries)
    assert after["repo-only"].active is True
    assert "repo-only" in reg.render_catalog_prompt()


def test_declarative_plugin_manifest_containment_trust_and_toggle(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "repo"
    ws.mkdir()

    # Path traversal in plugin.json must be flagged and plugin stays inactive
    bad_dir = _make_plugin(
        home / "plugins",
        "bad-plug",
        name="bad-plug",
        with_skill=False,
        with_rule=False,
        manifest_override={"rules": ["../../etc/passwd"]},
    )
    assert bad_dir.is_dir()

    # Workspace plugin blocked until trusted
    _make_plugin(ws / ".rill" / "plugins", "ws-pack", name="ws-pack")

    preg = PluginRegistry(home=home, workspace=ws)
    sreg = SkillRegistry(home=home, workspace=ws)

    bad = preg.get("bad-plug")
    assert bad is not None and bad.active is False
    assert bad.blocked_reason == "invalid_manifest"
    assert any("escapes plugin root" in e for e in bad.errors)

    ws_p = preg.get("ws-pack")
    assert ws_p is not None and ws_p.trusted is False and ws_p.active is False
    assert sreg.get("bundle-skill") is None  # plugin inactive => bundled skill absent

    # Grant trust -> plugin activates, bundled skill & rule become active
    TrustStore(home / "trust.json").grant(ws, scopes=["plugins"])
    ws_p2 = preg.get("ws-pack")
    assert ws_p2 is not None and ws_p2.active is True
    assert ws_p2.mcp_server_names == ["demo-mcp"]
    sk = sreg.get("bundle-skill")
    assert sk is not None and sk.source == "plugin:ws-pack" and sk.active is True
    assert "Always verify patch diffs" in preg.render_rules_prompt()

    # Disable plugin -> removes bundled skill & rules
    preg.set_enabled("ws-pack", enabled=False)
    assert preg.get("ws-pack").active is False
    assert sreg.get("bundle-skill") is None
    assert preg.render_rules_prompt() == ""


def test_prompt_progressive_disclosure_and_docker_staging(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "repo"
    ws.mkdir()
    _make_skill(
        home / "skills",
        "audit-guide",
        name="audit-guide",
        desc="Check parser boundaries",
        body="SECRET_BODY_SHOULD_NOT_BE_INLINED_AT_STARTUP",
    )
    _make_plugin(home / "plugins", "sec-rules", name="sec-rules", with_skill=False, with_rule=True)

    spec_on = RunSpec(task="Audit repo", workdir=ws, config_home=home, enable_extensions=True)
    prompt_on = _compose_prompt(spec_on, {})
    assert "[Available Skills]" in prompt_on
    assert "audit-guide" in prompt_on
    assert "Check parser boundaries" in prompt_on
    assert "SECRET_BODY_SHOULD_NOT_BE_INLINED_AT_STARTUP" not in prompt_on
    assert "[Active Plugin Rules]" in prompt_on
    assert "Always verify patch diffs" in prompt_on

    # --no-extensions disables both
    spec_off = RunSpec(task="Audit repo", workdir=ws, config_home=home, enable_extensions=False)
    prompt_off = _compose_prompt(spec_off, {})
    assert "[Available Skills]" not in prompt_off
    assert "[Active Plugin Rules]" not in prompt_off

    # Docker staging copies SKILL.md and points to /session/...
    sreg = SkillRegistry(home=home, workspace=ws)
    staged_dir = tmp_path / "session" / "rill_meta" / "extensions" / "skills"
    staged = sreg.stage_active_skills(staged_dir)
    assert len(staged) == 1
    assert (staged_dir / "audit-guide" / "SKILL.md").is_file()
    docker_catalog = sreg.render_catalog_prompt(path_prefix="/session/rill_meta/extensions", staged=staged)
    assert "/session/rill_meta/extensions/skills/audit-guide/SKILL.md" in docker_catalog


def test_cli_skills_plugins_and_doctor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    src_skill = _make_skill(tmp_path / "src", "my-skill", name="my-skill", desc="Local skill")
    src_plug = _make_plugin(tmp_path / "src", "my-plug", name="my-plug")

    assert cli_main(["skills", "--workspace", str(ws), "install", str(src_skill)]) == 0
    capsys.readouterr()
    assert cli_main(["plugins", "--workspace", str(ws), "install", str(src_plug)]) == 0
    capsys.readouterr()

    assert cli_main(["skills", "--workspace", str(ws), "list", "--json"]) == 0
    sk_out = json.loads(capsys.readouterr().out)
    names = {x["name"] for x in sk_out["skills"]}
    assert {"my-skill", "bundle-skill"}.issubset(names)

    assert cli_main(["skills", "--workspace", str(ws), "disable", "my-skill"]) == 0
    capsys.readouterr()
    assert cli_main(["skills", "--workspace", str(ws), "show", "my-skill"]) == 0
    show_out = json.loads(capsys.readouterr().out)
    assert show_out["enabled"] is False
    assert "Follow these steps." in show_out["content"]

    doc = run_doctor(workspace=ws, home=home)
    assert doc["extensions"]["plugins_active"] == 1
    assert doc["extensions"]["skills_total"] >= 2
    assert any(c["name"] == "extensions" for c in doc["checks"])

    assert cli_main(["skills", "--workspace", str(ws), "remove", "my-skill"]) == 0
    capsys.readouterr()
    assert cli_main(["plugins", "--workspace", str(ws), "remove", "my-plug"]) == 0
    capsys.readouterr()


def test_workbench_extensions_api(tmp_path: Path) -> None:
    fastapi = pytest.importorskip("fastapi")
    _ = fastapi
    from fastapi.testclient import TestClient
    from rill.workbench import create_workbench_app

    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    src_skill = _make_skill(tmp_path / "src", "api-skill", name="api-skill", desc="API skill")
    src_plug = _make_plugin(tmp_path / "src", "api-plug", name="api-plug")

    app = create_workbench_app(home=home)
    client = TestClient(app)

    r = client.post("/api/v1/extensions/skills/install", params={"workspace": str(ws)}, json={"source_path": str(src_skill)})
    assert r.status_code == 200
    assert r.json()["skill"]["name"] == "api-skill"

    r = client.post("/api/v1/extensions/plugins/install", params={"workspace": str(ws)}, json={"source_path": str(src_plug)})
    assert r.status_code == 200
    assert r.json()["plugin"]["name"] == "api-plug"

    r = client.get("/api/v1/extensions", params={"workspace": str(ws)})
    assert r.status_code == 200
    body = r.json()
    assert any(s["name"] == "api-skill" for s in body["skills"])
    assert any(p["name"] == "api-plug" for p in body["plugins"])

    r = client.post(
        "/api/v1/extensions/skills/api-skill/toggle",
        params={"workspace": str(ws)},
        json={"enabled": False},
    )
    assert r.status_code == 200
    assert r.json()["skill"]["active"] is False

    r = client.get("/api/v1/extensions/skills/api-skill", params={"workspace": str(ws)})
    assert r.status_code == 200
    assert "Follow these steps." in r.json()["skill"]["content"]

    r = client.delete("/api/v1/extensions/skills/api-skill", params={"workspace": str(ws)})
    assert r.status_code == 200
    r = client.delete("/api/v1/extensions/plugins/api-plug", params={"workspace": str(ws)})
    assert r.status_code == 200


def test_worker_launch_preserves_pythonpath_and_logs_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rill.service.manager import RillService, TaskRequest
    from rill.service.worker import AutomationQueue

    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    svc = RillService(home=home)
    q = AutomationQueue(svc)

    captured: dict[str, object] = {}

    class _FakeProc:
        pid = os.getpid()

        def wait(self) -> int:
            return 0

    def _fake_popen(argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs.get("env")
        captured["cwd"] = kwargs.get("cwd")
        stderr_fh = kwargs.get("stderr")
        if stderr_fh is not None:
            stderr_fh.write(b"simulated worker diagnostic\n")
            stderr_fh.flush()
        return _FakeProc()

    monkeypatch.setenv("PYTHONPATH", "/custom/extra/path")
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(svc, "_validate_provider_config", lambda _cfg: None)

    req = TaskRequest(
        task="Check worker launch",
        workdir=ws,
        kind="campaign",
        interaction_mode="autonomous",
        sandbox="local",
        max_waves=1,
        max_wall_s=120,
        max_total_cost=0.10,
    )
    out = q.enqueue(req)
    env = captured["env"]
    assert isinstance(env, dict)
    assert "/custom/extra/path" in env["PYTHONPATH"].split(os.pathsep)
    assert Path(str(captured["cwd"])).is_dir()
    stderr_log = Path(out["stderr_log"])
    assert stderr_log.is_file()
    assert "simulated worker diagnostic" in stderr_log.read_text(encoding="utf-8")
