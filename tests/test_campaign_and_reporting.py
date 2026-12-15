"""Tests for cross-platform shell timeout, profiles, StuckGuard, campaign --resume, and offline reporting."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from rill.campaign import CampaignConfig, _is_campaign_complete, run_campaign
from rill.core.goal import GoalCriterion, GoalStore
from rill.policies.stuck_guard import StuckGuardModule
from rill.profiles import resolve_profile
from rill.reporting import main as reporting_main
from rill.runtime.win_shell import resolve_shell, run_with_tree_timeout


def test_shell_resolution_and_process_tree_timeout() -> None:
    shell_argv, shell_kind = resolve_shell()
    assert isinstance(shell_argv, list) and len(shell_argv) >= 1 and shell_kind in ("bash", "powershell")

    rc, out, _err, timed_out = run_with_tree_timeout([sys.executable, "-c", "print('rill-ok')"], timeout_s=10)
    assert rc == 0 and timed_out is False and "rill-ok" in out

    rc2, _out2, _err2, timed_out2 = run_with_tree_timeout([sys.executable, "-c", "import time; time.sleep(5)"], timeout_s=1)
    assert timed_out2 is True and rc2 != 0


def test_profiles_and_stuck_guard_fact_vs_strategy_separation() -> None:
    f_neu, meta_neu = resolve_profile("neutral", mode="audit")
    assert f_neu.stuck_guard is False and f_neu.verifier is False and meta_neu["packs"] == []

    f_obj, meta_obj = resolve_profile("objective", mode="audit")
    assert f_obj.stuck_guard is True and f_obj.stuck_emit_strategy_nudge is False and meta_obj["packs"] == []

    f_sec, meta_sec = resolve_profile("security", mode="audit")
    assert f_sec.verifier is True and f_sec.stuck_emit_strategy_nudge is True
    assert "rill.packs.security" in meta_sec["packs"]

    # Fact-only StuckGuard emits objective repetition counts without strategy advice
    class _FakeAgent:
        meta = {"turns": 4}

    sg_fact = StuckGuardModule(emit_strategy_nudge=False)
    for _ in range(3):
        sg_fact.on_bash_detail("cat missing.txt", 1, 0.1, Path("out.txt"), "No such file")
    msg = sg_fact.post_turn(_FakeAgent())
    assert msg is not None and ("stagnation" in msg.lower() or "repeated" in msg.lower() or "consecutive" in msg.lower())
    assert "pivot" not in msg.lower() and "do not repeat" not in msg.lower()


def test_campaign_defaults_airgap_off_and_strict_completion_marker(tmp_path: Path) -> None:
    cfg = CampaignConfig(task="Audit", workdir=tmp_path, campaign_dir=tmp_path / "camp")
    assert cfg.docker_egress_allowlist is None  # normal network by default; --airgap is opt-in
    assert cfg.sandbox == "docker"
    assert cfg.wave_max_turns is None  # unlimited default wave turns

    assert _is_campaign_complete("Done.\n[CAMPAIGN_COMPLETE]\n") is True
    assert _is_campaign_complete("No [CAMPAIGN_COMPLETE] yet — still working.") is False


def test_campaign_resume_preserves_authoritative_goal_and_offline_reporting(tmp_path: Path, monkeypatch, capsys) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    camp_dir = tmp_path / "camp"
    meta_dir = camp_dir / "campaign_meta"
    meta_dir.mkdir(parents=True)

    # Simulate wave 1 completed + user revised goal before --resume
    gpath = meta_dir / "goal.json"
    store = GoalStore(gpath, objective="Write part1.json", criteria=[GoalCriterion("C1", "part1", kind="file_nonempty", path="part1.json")])
    (ws / "part1.json").write_text('{"ok": true}', encoding="utf-8")
    store.prove_criterion(workspace=ws, criterion_id="C1", reason="done")
    store.apply_user_revision(
        objective="Also write part2.json",
        criteria=[
            GoalCriterion("C1", "part1", kind="file_nonempty", path="part1.json"),
            GoalCriterion("C2", "part2", kind="file_nonempty", path="part2.json"),
        ],
    )
    (meta_dir / "campaign_state.json").write_text(
        json.dumps({"next_wave": 2, "cumulative_cost_usd": 0.01, "waves": [{"wave": 1, "status": "done"}], "handoff": "Old handoff: only part1 needed"}),
        encoding="utf-8",
    )

    seen_prompts: list[str] = []

    def fake_run_agent(spec):
        seen_prompts.append(spec.task)
        (ws / "part2.json").write_text('{"part": 2}', encoding="utf-8")
        GoalStore(gpath).prove_criterion(workspace=ws, criterion_id="C2", reason="written")
        return {
            "status": "done",
            "elapsed_s": 1.0,
            "turns": 2,
            "tool_calls": 2,
            "cost_usd": 0.002,
            "cost_known": True,
            "last_context_tokens": 1000,
            "reply": "Completed part2.\n[CAMPAIGN_COMPLETE]",
            "goal_summary": GoalStore(gpath).summary(),
        }

    monkeypatch.setattr("rill.campaign.run_agent", fake_run_agent)
    summary = run_campaign(CampaignConfig(
        task="Original task",
        workdir=ws,
        campaign_dir=camp_dir,
        sandbox="local",
        resume=True,
        enable_goal_tool=True,
    ))
    assert summary["status"] == "completed_by_model"
    assert summary["waves_run"] == 2
    assert any("Also write part2.json" in p for p in seen_prompts)

    # Offline reporting verifies the saved campaign summary cleanly
    _ = capsys.readouterr()
    rc = reporting_main([
        str(camp_dir / "campaign_summary.json"),
        "--workspace", str(ws),
        "--require-json", "part2.json",
    ])
    assert rc == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["artifact_checks"]["status"] == "passed"
