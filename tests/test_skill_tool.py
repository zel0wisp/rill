"""Native skill retrieval against local and staged run catalogs."""
import json

import pytest

from rill.config.settings import TrustStore
from rill.extensions.skill_tool import SkillIndex
from rill.extensions.skills import SkillRegistry
from rill.runner import Agent, RunSpec, _run_local


def make_skill(root, name, description, body="body"):
    directory = root / "skills" / name
    directory.mkdir(parents=True)
    file = directory / "SKILL.md"
    file.write_text(f"---\nname: {name}\ndescription: {description}\n---\n{body}", encoding="utf-8")
    return file


def test_retrieve_omitted_skill_in_main_and_team(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for i in range(12):
        make_skill(home, f"alpha-{i:02d}", "general reports")
    target = make_skill(home, "zeta", "财务 报表 CSV", "private-body" + "好" * 6500)
    monkeypatch.setenv("RILL_SKILL_CATALOG_MAX_CHARS", "300")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline")
    seen = []

    def offline_run(agent):
        assert "skills" in [t["name"] for t in agent.tools]
        _, handle, meta = agent._custom_tools["skills"]
        assert meta.read_only and not meta.writes_state
        page = json.loads(handle({"action": "list", "offset": 10}, 1))
        assert page["total"] == 13 and page["next_offset"] is None
        result = json.loads(handle({"action": "search", "query": "csv 报表"}, 2))
        assert [s["name"] for s in result["items"]] == ["zeta"]
        assert "private-body" not in str(result)
        first = json.loads(handle({"action": "read", "name": "zeta"}, 3))
        assert first["next_offset"] and first["content"]
        last = json.loads(handle({"action": "read", "name": "zeta", "offset": first["next_offset"]}, 4))
        assert last["next_offset"] is None
        assert first["content"] + last["content"] == target.read_text(encoding="utf-8")
        seen.append(agent)
        if "team" in agent._custom_tools:
            team = agent._custom_tools["team"][1]
            assert json.loads(team({"action": "spawn", "name": "editor", "role": "editor", "task": "read"}, 5))["ok"]
            done = json.loads(team({"action": "wait", "names": ["editor"], "timeout_s": 10}, 6))
            assert done["members"][0]["status"] == "done"
        return 0

    monkeypatch.setattr(Agent, "run", offline_run)
    session = tmp_path / "session"
    _run_local(RunSpec(task="notes", workdir=tmp_path, session_dir=session, config_home=home,
                       provider_preset="deepseek", enable_team_tool=True))
    assert len(seen) == 2
    prompt = (session / "prompt.md").read_text(encoding="utf-8")
    assert "zeta" not in prompt and "private-body" not in prompt
    assert "zeta" in (session / "rill_meta/extensions/SKILLS.md").read_text(encoding="utf-8")


def test_effective_skills_only_and_exact_name_reads(tmp_path):
    home, ws = tmp_path / "home", tmp_path / "repo"
    make_skill(home, "notes", "summary", "user notes")
    make_skill(home, "other", "notes glossary")
    make_skill(ws / ".rill", "notes", "workspace", "workspace notes")
    make_skill(ws / ".rill", "local", "workspace")
    make_skill(home, "disabled", "other")
    reg = SkillRegistry(home=home, workspace=ws)
    reg.set_enabled("disabled", enabled=False)
    index = SkillIndex(reg.catalog_entries())
    hit = index.lookup({"action": "search", "query": "NOTES", "limit": 1})
    assert hit["items"][0]["name"] == "notes" and hit["next_offset"] == 1
    assert index.lookup({"action": "search", "query": "absent"})["total"] == 0
    for name in ("disabled", "local", "../notes", str(home / "skills/notes/SKILL.md")):
        assert not json.loads(index.handle({"action": "read", "name": name}, 1))["ok"]
    TrustStore(home / "trust.json").grant(ws, scopes=["skills"])
    index = SkillIndex(reg.catalog_entries())
    assert index.lookup({"action": "read", "name": "local"})["source"] == "workspace"
    assert "user notes" in index.lookup({"action": "read", "name": "notes"})["content"]


@pytest.mark.parametrize("args", [
    {"action": "search", "query": " "}, {"action": "read", "name": []},
    {"action": "list", "limit": 21}, {"action": "list", "offset": -1}, {"action": "run"},
])
def test_invalid_requests_return_structured_errors(args):
    assert not json.loads(SkillIndex([]).handle(args, 1))["ok"]


def test_no_extensions_suppresses_tool_even_with_staged_files(tmp_path, monkeypatch):
    home = tmp_path / "home"
    make_skill(home, "notes", "summary")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline")
    tools = []
    monkeypatch.setattr(Agent, "run", lambda agent: tools.extend(t["name"] for t in agent.tools) or 0)
    _run_local(RunSpec(task="notes", workdir=tmp_path, config_home=home, provider_preset="deepseek",
                       enable_extensions=False), staged_skills=SkillRegistry(home=home).catalog_entries())
    assert "bash" in tools and "skills" not in tools
