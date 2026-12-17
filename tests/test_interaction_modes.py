"""Offline contracts for Workbench conversations and user-owned automation."""
from pathlib import Path

import pytest

from rill.config.models import ModelRegistry
from rill.service import RillService, TaskRequest


def test_chat_uses_interactive_submit_from_first_message(tmp_path):
    calls = []

    def respond(spec):
        calls.append(spec.followup_message)
        return {"status": "idle", "reply": "OK"}

    home = tmp_path / "home"
    ModelRegistry(home=home, workspace=tmp_path).add_model(
        alias="offline", model="demo", api_base="http://127.0.0.1:11434/v1", free=True)
    svc = RillService(home=home, run_executor=respond)
    first = svc.run_task(TaskRequest(task="First", workdir=tmp_path, provider="offline",
                                     interaction_mode="chat", profile="neutral"))
    tid = first["task_id"]
    assert first["lifecycle_status"] == "idle"
    svc.send_message(tid, "Second")
    assert svc.wait_task(tid).status == "idle"
    assert calls == ["First", "Second"]
    assert svc.store.list_tasks()[0]["interaction_mode"] == "chat"
    assert "task.completed" not in [e.type for e in svc.store.get_events(tid)]


def automation(ws: Path, **kw):
    return TaskRequest(task="Prepare report", workdir=ws, sandbox="local", profile="neutral",
                       interaction_mode="autonomous", kind="campaign", **kw)


def test_automation_rechecks_delivery_before_completion(tmp_path, monkeypatch):
    calls = []

    def wave(spec):
        calls.append(spec.task)
        if len(calls) == 2:
            (tmp_path / "report.json").write_text('{"ok":true}', encoding="utf-8")
        return {"status": "done", "reply": "[CAMPAIGN_COMPLETE]"}

    monkeypatch.setattr("rill.campaign.run_agent", wave)
    svc = RillService(home=tmp_path / "home")
    result = svc.run_task(automation(tmp_path, max_waves=2, acceptance="json_valid", deliverable="report.json"))
    assert len(calls) == 2 and "Delivery check failed" in calls[1]
    assert result["lifecycle_status"] == "completed"
    assert result["outcome"]["acceptance"]["status"] == "passed"


def test_unverified_automation_waits_for_explicit_review(tmp_path, monkeypatch):
    monkeypatch.setattr("rill.campaign.run_agent", lambda spec: {"status": "done", "reply": "[CAMPAIGN_COMPLETE]"})
    svc = RillService(home=tmp_path / "home")
    result = svc.run_task(automation(tmp_path, max_waves=1))
    assert result["lifecycle_status"] == "waiting_approval"
    assert svc.accept_delivery(result["task_id"])["status"] == "completed"
    with pytest.raises(ValueError):
        svc.accept_delivery(result["task_id"])
    missing = svc.run_task(automation(tmp_path, max_waves=1, acceptance="file_nonempty", deliverable="missing"))
    assert missing["lifecycle_status"] == "paused"
    with pytest.raises(ValueError):
        svc.accept_delivery(missing["task_id"])


def test_invalid_conversion_and_path_create_no_task(tmp_path):
    svc = RillService(home=tmp_path / "home")
    for req in [automation(tmp_path, source_chat_id="unknown"),
                automation(tmp_path, acceptance="file_nonempty", deliverable="../outside")]:
        with pytest.raises(ValueError):
            svc.run_task(req)
    assert not svc.store.list_tasks()
