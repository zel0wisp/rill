"""Offline HTTP/SSE integration tests for the optional Rill Workbench backend (PR #3).

Core CLI/helper checks run even without `[ui]` installed; HTTP/SSE server tests run
automatically whenever `fastapi` and `uvicorn` are available (verified in CI `[dev,ui]` job).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
import time
from pathlib import Path
from typing import Iterator

import pytest
import requests

from rill.cli import main as cli_main
from rill.config.models import ModelRegistry
from rill.core.goal import GoalCriterion, GoalStore
from rill.core.graph_memory import ExplorationGraphStore
from rill.service import RillService, TaskRequest
from rill.workbench import is_loopback_host


@contextlib.contextmanager
def _live_workbench_server(app) -> Iterator[str]:
    uvicorn = pytest.importorskip("uvicorn")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(32)
    port = sock.getsockname()[1]

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    th = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{port}"

    deadline = time.monotonic() + 8.0
    ready = False
    while time.monotonic() < deadline:
        try:
            r = requests.get(f"{base_url}/api/v1/health", timeout=0.5)
            if r.status_code == 200:
                ready = True
                break
        except requests.RequestException:
            time.sleep(0.05)
    assert ready, "Workbench uvicorn server did not become ready in time"

    try:
        yield base_url
    finally:
        server.should_exit = True
        th.join(timeout=5.0)
        try:
            sock.close()
        except OSError:
            pass


def _parse_sse_frames(resp: requests.Response) -> list[dict]:
    frames: list[dict] = []
    cur_id = None
    cur_event = None
    cur_data: list[str] = []
    for raw_line in resp.iter_lines(decode_unicode=True):
        if raw_line is None:
            continue
        line = str(raw_line)
        if line == "":
            if cur_data:
                frames.append({
                    "id": int(cur_id) if cur_id is not None else None,
                    "event": cur_event,
                    "data": json.loads("\n".join(cur_data)),
                })
            cur_id = None
            cur_event = None
            cur_data = []
        elif line.startswith(":"):
            continue
        elif line.startswith("id:"):
            cur_id = line[3:].strip()
        elif line.startswith("event:"):
            cur_event = line[6:].strip()
        elif line.startswith("data:"):
            cur_data.append(line[5:].strip())
    return frames


def _register_offline_free(home: Path, ws: Path, alias: str = "offline-free") -> None:
    ModelRegistry(home=home, workspace=ws).add_model(
        alias=alias,
        model="demo-local",
        api_base="http://127.0.0.1:11434/v1",
        free=True,
        set_as_default=True,
    )


def test_is_loopback_host_classification() -> None:
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("127.0.0.2") is True
    assert is_loopback_host("0.0.0.0") is False
    assert is_loopback_host("192.168.1.50") is False
    assert is_loopback_host("example.com") is False


def test_cli_ui_refuses_unauthenticated_non_loopback_bind(monkeypatch, capsys) -> None:
    pytest.importorskip("fastapi")
    pytest.importorskip("uvicorn")
    monkeypatch.delenv("RILL_UI_TOKEN", raising=False)
    rc = cli_main(["ui", "--host", "0.0.0.0", "--port", "8787"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "non-loopback" in err.lower()


def test_workbench_health_doctor_config_trust_and_models_without_secret_leak(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from rill.workbench import create_workbench_app

    home = tmp_path / "rill_home"
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    app = create_workbench_app(service=RillService(home=home))
    with _live_workbench_server(app) as base:
        h = requests.get(f"{base}/api/v1/health", timeout=5).json()
        assert h["ok"] is True and h["auth_required"] is False and h["static_ui_ready"] is True

        # Add custom model with secret key and verify secret NEVER leaks in GET /models
        secret_val = "sk-workbench-secret-do-not-leak-999"
        add_r = requests.post(
            f"{base}/api/v1/models",
            params={"workspace": str(ws)},
            json={
                "alias": "wb-local",
                "model": "qwen3-demo",
                "api_base": "http://127.0.0.1:11434/v1",
                "api_key": secret_val,
                "free": True,
                "max_concurrency": 2,
                "set_as_default": True,
            },
            timeout=5,
        )
        assert add_r.status_code == 201, add_r.text
        assert secret_val not in add_r.text

        # Partial pricing rejected with 400
        bad_price = requests.post(
            f"{base}/api/v1/models",
            json={
                "alias": "bad-p",
                "model": "m",
                "api_base": "https://example.invalid/v1",
                "input_price_per_1m": 0.5,
            },
            timeout=5,
        )
        assert bad_price.status_code == 400

        models_r = requests.get(f"{base}/api/v1/models", params={"workspace": str(ws)}, timeout=5)
        assert models_r.status_code == 200
        assert secret_val not in models_r.text
        mjson = models_r.json()
        assert mjson["default"] == "wb-local"
        wb = next(m for m in mjson["models"] if m["alias"] == "wb-local")
        assert wb["key_configured"] is True

        # Config update & trust grant/revoke
        cfg_r = requests.put(
            f"{base}/api/v1/config/max_turns",
            params={"workspace": str(ws)},
            json={"value": 42},
            timeout=5,
        )
        assert cfg_r.status_code == 200 and cfg_r.json()["value"] == 42
        cfg_get = requests.get(f"{base}/api/v1/config", params={"workspace": str(ws)}, timeout=5).json()
        assert cfg_get["values"]["max_turns"] == 42

        tr_r = requests.post(f"{base}/api/v1/trust", json={"workspace": str(ws), "note": "dev"}, timeout=5)
        assert tr_r.status_code == 200 and tr_r.json()["ok"] is True
        untr_r = requests.delete(f"{base}/api/v1/trust", params={"workspace": str(ws)}, timeout=5)
        assert untr_r.status_code == 200 and untr_r.json()["revoked"] is True

        doc_r = requests.get(f"{base}/api/v1/doctor", params={"workspace": str(ws)}, timeout=5)
        assert doc_r.status_code == 200 and doc_r.json()["ok"] is True

        del_r = requests.delete(f"{base}/api/v1/models/wb-local", params={"workspace": str(ws)}, timeout=5)
        assert del_r.status_code == 200 and del_r.json()["removed"] == "wb-local"


def test_workbench_token_auth_for_rest_and_sse(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from rill.workbench import create_workbench_app

    home = tmp_path / "rill_home"
    monkeypatch.setenv("RILL_HOME", str(home))
    app = create_workbench_app(service=RillService(home=home), auth_token="wb-secret-token")

    with _live_workbench_server(app) as base:
        h = requests.get(f"{base}/api/v1/health", timeout=5).json()
        assert h["auth_required"] is True

        # Unauthorized without token or with wrong token
        assert requests.get(f"{base}/api/v1/tasks", timeout=5).status_code == 401
        assert requests.get(
            f"{base}/api/v1/tasks",
            headers={"Authorization": "Bearer wrong-token"},
            timeout=5,
        ).status_code == 401

        # Authorized via Bearer header AND via ?token= query param (for browser EventSource)
        r_hdr = requests.get(
            f"{base}/api/v1/tasks",
            headers={"Authorization": "Bearer wb-secret-token"},
            timeout=5,
        )
        assert r_hdr.status_code == 200 and r_hdr.json()["count"] == 0
        r_qry = requests.get(
            f"{base}/api/v1/tasks",
            params={"token": "wb-secret-token"},
            timeout=5,
        )
        assert r_qry.status_code == 200 and r_qry.json()["count"] == 0


def test_workbench_tasks_dual_graph_goal_steer_files_and_validation(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from rill.workbench import create_workbench_app

    home = tmp_path / "rill_home"
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "parser.c").write_text("int parse_hdr(const char *p) { return p != 0; }\n", encoding="utf-8")
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET_OUTSIDE_WORKSPACE", encoding="utf-8")
    mem_path = tmp_path / "memory.json"
    monkeypatch.setenv("RILL_HOME", str(home))
    _register_offline_free(home, ws)

    def fake_run(spec):
        gstore = GoalStore(
            spec.session_dir / "rill_meta" / "goal.json",
            objective=spec.task,
            criteria=[GoalCriterion("C1", "Check parser.c", kind="file_nonempty", path="parser.c")],
        )
        gstore.propose_revision(
            rationale="Add helper.c to scope",
            proposed_objective="Audit parser.c and helper.c",
            proposed_scope=["parser.c", "helper.c"],
        )
        mstore = ExplorationGraphStore(mem_path)
        ev = mstore.record_evidence(kind="file_excerpt", summary="parse_hdr", rel_path="parser.c", workspace=ws)
        mstore.add_node(kind="finding", summary="Missing null check", scope="parser", evidence_ids=[ev["evidence_id"]])
        log_dir = spec.session_dir / "log"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "result.md").write_text("# done\n\nProposed scope expansion.\n", encoding="utf-8")
        if spec.event_bus is not None:
            spec.event_bus.emit("settlement.started", actor="system", payload={"reason": "task_deadline"})
        return {
            "status": "done",
            "exit_code": 0,
            "turns": 2,
            "cost_usd": 0.0,
            "cost_known": True,
            "goal_summary": gstore.summary(),
            "reply": "Proposed scope expansion.",
        }

    svc = RillService(home=home, run_executor=fake_run)
    app = create_workbench_app(service=svc)

    with _live_workbench_server(app) as base:
        # 1. Invalid provider returns 400 and leaves ZERO ghost tasks
        bad = requests.post(
            f"{base}/api/v1/tasks",
            json={"task": "fail", "workdir": str(ws), "provider": "nonexistent-provider"},
            timeout=5,
        )
        assert bad.status_code == 400
        assert requests.get(f"{base}/api/v1/tasks", timeout=5).json()["count"] == 0

        # 2. Valid async task start
        created = requests.post(
            f"{base}/api/v1/tasks",
            json={
                "task": "Audit parser.c",
                "workdir": str(ws),
                "profile": "neutral",
                "provider": "offline-free",
                "max_total_cost": 0.0,
                "memory_path": str(mem_path),
            },
            timeout=5,
        )
        assert created.status_code == 201, created.text
        tid = created.json()["task_id"]
        rec = svc.wait_task(tid, timeout_s=5.0)
        assert rec is not None and rec.status == "waiting_approval"

        # 3. Snapshot, Dual-Graph, Goal, Team, Artifacts
        snap = requests.get(f"{base}/api/v1/tasks/{tid}", timeout=5).json()
        assert snap["task"]["status"] == "waiting_approval"
        graph = requests.get(f"{base}/api/v1/tasks/{tid}/graph", timeout=5).json()
        assert graph["summary"]["exploration_nodes"] >= 3
        assert graph["summary"]["asset_nodes"] >= 1
        assert graph["summary"]["anchors"] >= 1

        arts = requests.get(f"{base}/api/v1/tasks/{tid}/artifacts", timeout=5).json()
        art_paths = {a["path"] for a in arts["artifacts"]}
        assert "log/result.md" in art_paths

        # 4. Safe confined file preview & path traversal rejection
        ok_file = requests.get(
            f"{base}/api/v1/tasks/{tid}/file",
            params={"root": "workdir", "path": "parser.c"},
            timeout=5,
        )
        assert ok_file.status_code == 200
        assert "parse_hdr" in ok_file.json()["content"]

        escape = requests.get(
            f"{base}/api/v1/tasks/{tid}/file",
            params={"root": "workdir", "path": "../outside_secret.txt"},
            timeout=5,
        )
        assert escape.status_code == 403

        # 5. Goal approval & manual revision sync task state
        url = f"{base}/api/v1/tasks/{tid}/goal"
        pid = requests.get(url, timeout=5).json()["goal"]["proposed_revision"]["proposal_id"]
        assert requests.post(url + "/decision", json={"approve": True}, timeout=5).status_code == 422
        stale = requests.post(url + "/decision", json={"approve": True, "proposal_id": "old"}, timeout=5)
        assert stale.status_code == 409
        dec = requests.post(
            url + "/decision",
            json={"approve": True, "proposal_id": pid, "note": "approved in UI"},
            timeout=5,
        )
        assert dec.status_code == 200
        assert dec.json()["task_status"] == "paused"
        assert dec.json()["objective"] == "Audit parser.c and helper.c"

        rev = requests.post(
            f"{base}/api/v1/tasks/{tid}/goal/revise",
            json={"objective": "Audit parser.c, helper.c, and decoder.c", "note": "manual UI edit"},
            timeout=5,
        )
        assert rev.status_code == 200
        assert rev.json()["goal"]["version"] == 3
        assert rev.json()["objective"] == "Audit parser.c, helper.c, and decoder.c"

        # 6. Steer team member
        st = requests.post(
            f"{base}/api/v1/tasks/{tid}/steer",
            json={"member": "parser-auditor", "message": "Check integer overflow"},
            timeout=5,
        )
        assert st.status_code == 200 and st.json()["ok"] is True


def test_workbench_sse_live_stream_stop_and_last_event_id_replay(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from rill.workbench import create_workbench_app

    home = tmp_path / "rill_home"
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))
    _register_offline_free(home, ws)

    started = threading.Event()
    cancel_fired = threading.Event()

    def live_run(spec):
        if spec.on_runtime_ready:
            spec.on_runtime_ready({"cancel_cb": cancel_fired.set, "team_manager": None})
        started.set()
        if spec.event_bus is not None:
            spec.event_bus.emit("turn.started", actor="parent", payload={"turn": 1})
        cancel_fired.wait(timeout=5.0)
        return {"status": "cancelled", "exit_code": 130, "turns": 1, "cost_usd": 0.0, "cost_known": True, "reply": ""}

    svc = RillService(home=home, run_executor=live_run)
    app = create_workbench_app(service=svc, sse_heartbeat_s=2.0, sse_poll_s=0.05)

    with _live_workbench_server(app) as base:
        created = requests.post(
            f"{base}/api/v1/tasks",
            json={
                "task": "Stream test",
                "workdir": str(ws),
                "profile": "neutral",
                "provider": "offline-free",
                "max_total_cost": 0.0,
            },
            timeout=5,
        )
        assert created.status_code == 201
        tid = created.json()["task_id"]
        assert started.wait(timeout=3.0)

        # Trigger live stop from another thread after SSE client attaches
        def _stop_later() -> None:
            time.sleep(0.15)
            requests.post(f"{base}/api/v1/tasks/{tid}/stop", json={"reason": "ui_stop_btn"}, timeout=5)

        stopper = threading.Thread(target=_stop_later, daemon=True)
        stopper.start()

        with requests.get(
            f"{base}/api/v1/tasks/{tid}/stream",
            params={"close_on_terminal": "true"},
            stream=True,
            timeout=10,
        ) as sse_resp:
            assert sse_resp.status_code == 200
            assert "text/event-stream" in sse_resp.headers.get("content-type", "")
            live_frames = _parse_sse_frames(sse_resp)

        stopper.join(timeout=3.0)
        svc.wait_task(tid, timeout_s=5.0)

        live_seqs = [f["id"] for f in live_frames]
        live_types = [f["event"] for f in live_frames]
        assert live_seqs == list(range(1, len(live_frames) + 1)), f"non-monotonic SSE seqs: {live_seqs}"
        assert "task.created" in live_types
        assert "turn.started" in live_types
        assert "task.stop_requested" in live_types
        assert "task.stopped" in live_types

        # Reconnect replay using HTTP Last-Event-ID header
        with requests.get(
            f"{base}/api/v1/tasks/{tid}/stream",
            params={"follow": "false"},
            headers={"Last-Event-ID": "2"},
            stream=True,
            timeout=5,
        ) as replay_resp:
            assert replay_resp.status_code == 200
            replayed = _parse_sse_frames(replay_resp)

        assert [f["id"] for f in replayed] == list(range(3, len(live_frames) + 1))

        # Stopping a completed task returns 409 Conflict
        svc_done = RillService(home=home, run_executor=lambda spec: {"status": "done", "exit_code": 0})
        done_res = svc_done.run_task(
            __import__("rill.service", fromlist=["TaskRequest"]).TaskRequest(
                task="Done task",
                workdir=ws,
                profile="neutral",
                provider="offline-free",
                max_total_cost=0.0,
            )
        )
        conflict = requests.post(f"{base}/api/v1/tasks/{done_res['task_id']}/stop", timeout=5)
        assert conflict.status_code == 409


def test_config_rejects_invalid_values_without_writing(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    from rill.workbench import create_workbench_app

    home = tmp_path / "home"
    with _live_workbench_server(create_workbench_app(home=home)) as base:
        config = f"{base}/api/v1/config"
        ok = requests.put(f"{config}/goal_tool", json={"value": "on"}, timeout=5)
        assert ok.status_code == 200 and ok.json()["value"] is True
        before = (home / "config.json").read_bytes()
        bad = [
            ("max_total_cost_usd", -1), ("max_total_cost_usd", "NaN"),
            ("max_turns", 1.9), ("max_turns", True), ("goal_tool", "maybe"),
            ("effort", "unknown"), ("profile", None),
        ]
        codes = [requests.put(f"{config}/{key}", json={"value": value}, timeout=5).status_code
                 for key, value in bad]
        assert codes == [400] * len(bad)
        assert (home / "config.json").read_bytes() == before


def test_file_preview_handles_partial_utf8_and_reports_full_size(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    from rill.workbench import create_workbench_app

    svc = RillService(home=tmp_path / "home", run_executor=lambda spec: {"status": "done"})
    tid = svc.run_task(TaskRequest(task="Report", workdir=tmp_path, profile="neutral"))["task_id"]
    data = "中文报告".encode("utf-8")
    (tmp_path / "report.txt").write_bytes(data)
    with _live_workbench_server(create_workbench_app(service=svc)) as base:
        url = f"{base}/api/v1/tasks/{tid}/file"
        preview = requests.get(url, params={"path": "report.txt", "max_bytes": 7}, timeout=5).json()
        assert preview["size_bytes"] == len(data) and preview["truncated"]
        assert preview["content"] == "中文"
        full = requests.get(url, params={"path": "report.txt", "max_bytes": len(data)}, timeout=5).json()
        assert not full["truncated"] and full["content"] == "中文报告"


@pytest.mark.parametrize("kind", ["run", "campaign"])
def test_task_uses_service_model_directory(tmp_path: Path, monkeypatch, kind: str) -> None:
    monkeypatch.setenv("RILL_HOME", str(tmp_path / "other"))
    home = tmp_path / "home"
    _register_offline_free(home, tmp_path)
    seen = []

    def fake_run(spec):
        seen.append(spec.config_home)
        return {"status": "done"}

    svc = RillService(home=home, run_executor=fake_run, campaign_executor=fake_run)
    task = svc.start_task(TaskRequest(task="Report", workdir=tmp_path, profile="neutral", kind=kind,
                                      provider="offline-free", max_total_cost=0.0))
    svc.wait_task(task["task_id"], timeout_s=5)
    assert seen == [home]


def test_stream_waits_for_final_event_from_another_service(tmp_path: Path, monkeypatch) -> None:
    from rill.core.events import EventBus
    from rill.workbench.sse import stream_task_events

    home = tmp_path / "home"
    monkeypatch.setenv("RILL_HOME", str(home))
    _register_offline_free(home, tmp_path)
    producer = RillService(home=home, run_executor=lambda spec: {"status": "done"})
    consumer = RillService(home=home)
    paused, release = threading.Event(), threading.Event()
    emit = EventBus.emit

    def delayed_emit(self, event_type, **kwargs):
        if event_type == "task.completed":
            paused.set()
            release.wait(5)
        return emit(self, event_type, **kwargs)

    monkeypatch.setattr(EventBus, "emit", delayed_emit)
    task = producer.start_task(TaskRequest(task="Report", workdir=tmp_path, profile="neutral",
                                           provider="offline-free", max_total_cost=0.0))
    tid = task["task_id"]

    async def check_stream():
        # Reconnect after the status change, but before the final event is appended.
        cursor = consumer.store.get_events(tid)[-1].seq
        stream = stream_task_events(consumer, tid, after_seq=cursor, event_types={"task.completed"},
                                    close_on_terminal=True, poll_s=0.02, heartbeat_s=0.04)
        assert (await anext(stream)).startswith(": ping")
        release.set()
        frames = [frame async for frame in stream if not frame.startswith(":")]
        assert len(frames) == 1 and frames[0].startswith(f"id: {cursor + 1}\nevent: task.completed\n")

    try:
        assert paused.wait(3)
        assert consumer.store.get_record(tid).status == "completed"
        asyncio.run(asyncio.wait_for(check_stream(), timeout=3))
    finally:
        release.set()
        producer.wait_task(tid, timeout_s=5)


def test_workbench_static_spa_mounting_and_api_priority(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from rill.workbench import create_workbench_app

    home = tmp_path / "rill_home"
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><html><body>RILL_WORKBENCH_SPA</body></html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('rill');", encoding="utf-8")
    monkeypatch.setenv("RILL_HOME", str(home))

    app = create_workbench_app(service=RillService(home=home), static_dir=dist)
    with _live_workbench_server(app) as base:
        assert requests.get(f"{base}/api/v1/health", timeout=5).json()["static_ui_ready"] is True
        assert "RILL_WORKBENCH_SPA" in requests.get(f"{base}/", timeout=5).text
        assert "RILL_WORKBENCH_SPA" in requests.get(f"{base}/tasks/run-abc", timeout=5).text
        assert "console.log('rill')" in requests.get(f"{base}/assets/app.js", timeout=5).text
        assert requests.get(f"{base}/api/v1/nonexistent", timeout=5).status_code == 404

    # Default bundled frontend (src/rill/workbench/static) mounts cleanly out of the box
    default_app = create_workbench_app(service=RillService(home=home))
    with _live_workbench_server(default_app) as base:
        assert requests.get(f"{base}/api/v1/health", timeout=5).json()["static_ui_ready"] is True
        html = requests.get(f"{base}/", timeout=5).text
        assert "Rill" in html and "<div id=\"root\"></div>" in html

    # Missing static_dir gracefully falls back to API-only JSON landing
    api_only_app = create_workbench_app(service=RillService(home=home), static_dir=tmp_path / "no_static")
    with _live_workbench_server(api_only_app) as base:
        assert requests.get(f"{base}/api/v1/health", timeout=5).json()["static_ui_ready"] is False
        assert requests.get(f"{base}/", timeout=5).json()["status"] == "api_ready"


def test_workbench_model_editor_and_catalog(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    from rill.workbench import create_workbench_app
    from rill.config import model_probe

    home = tmp_path / "home"
    monkeypatch.setenv("RILL_HOME", str(home))
    monkeypatch.delenv("RILL_MODEL", raising=False)
    monkeypatch.delenv("ZHIPU_API_KEY", raising=False)
    requests_seen = []

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def request(self, method, url, **kwargs):
            requests_seen.append((method, url, kwargs))
            assert kwargs["allow_redirects"] is False
            response = requests.Response()
            response.status_code = 200
            result = {"data": [{"id": "beta"}, {"id": "alpha"}, {"id": "alpha"}]}
            if method == "POST":
                result = {"choices": [{"message": {"content": "OK"}}]}
            response._content = json.dumps(result).encode()
            response._content_consumed = True
            return response

    # Patch only the provider client. Exercise the real HTTP API on loopback.
    from types import SimpleNamespace
    monkeypatch.setattr(model_probe, "requests", SimpleNamespace(Session=FakeSession))
    app = create_workbench_app(service=RillService(home=home))
    with _live_workbench_server(app) as base:
        url = base + "/api/v1/models"
        conn = {"api_base": "https://example.invalid/v1", "protocol": "openai-chat"}
        draft = dict(conn, alias="sample", model="alpha", set_as_default=True)
        dummy = "test-value-for-local-fixture"
        query = requests.post(url + "/discover", json=dict(conn, api_key=dummy), timeout=4)
        assert query.json()["models"] == ["alpha", "beta"]
        assert dummy not in query.text
        assert not (home / "credentials.json").exists()
        assert requests.post(url, json=dict(draft, api_key=dummy), timeout=4).status_code == 201
        assert requests.post(url, json=draft, timeout=4).status_code == 409
        draft.update(model="beta", set_as_default=False, alias="changed")
        edited = requests.put(url + "/sample", json=draft, timeout=4)
        assert edited.ok and dummy not in edited.text
        assert requests.get(url, timeout=4).json()["default"] == "changed"
        probe = dict(conn, saved_alias="changed", model="beta")
        reply = requests.post(url + "/test", json=probe, timeout=4)
        assert reply.ok and reply.json()["latency_ms"] >= 1 and dummy not in reply.text
        assert requests_seen[-1][2]["headers"]["Authorization"] == "Bearer " + dummy
        assert requests_seen[-1][1] == conn["api_base"] + "/chat/completions"
        other = "https://other.invalid/v1"
        assert requests.post(url + "/test", json=dict(probe, api_base=other), timeout=4).status_code == 400
        assert len(requests_seen) == 2
        assert requests.put(url + "/changed", json=dict(draft, api_base=other), timeout=4).status_code == 400
        assert requests.delete(url + "/changed", timeout=4).ok
        assert dummy not in (home / "credentials.json").read_text()
        assert requests.get(url, timeout=4).json()["default"] == "deepseek"
        override = dict(conn, alias="glm", model="new-model")
        assert requests.put(url + "/glm", json=override, timeout=4).ok
        assert requests.delete(url + "/glm", timeout=4).ok
        assert ModelRegistry(home=home).get("glm").source == "builtin"


@pytest.mark.parametrize("protocol, path, body", [
    ("anthropic", "/v1/messages", {"content": [{"type": "text", "text": "OK"}]}),
    ("openai-responses", "/v1/responses", {"output": [{"content": [{"type": "output_text", "text": "OK"}]}]}),
    ("openai-chat", "/v1/chat/completions", {"choices": [{"message": {"content": "OK"}}]}),
])
def test_provider_reply_protocols(monkeypatch, protocol, path, body) -> None:
    from rill.config.model_probe import check_provider

    def send(session, method, url, **kwargs):
        assert url == "https://example.invalid" + path
        assert method == "POST" and kwargs["json"]["model"] == "sample"
        assert ("x-api-key" in kwargs["headers"]) == (protocol == "anthropic")
        response = requests.Response()
        response.status_code = 200
        response._content_consumed = True
        response._content = json.dumps(body).encode()
        return response

    monkeypatch.setattr(requests.Session, "request", send)
    options = dict(base="https://example.invalid/v1", model="sample", key="fixture", protocol=protocol)
    assert check_provider(**options)["latency_ms"] > 0
    body.clear()
    with pytest.raises(ValueError):
        check_provider(**options)


@pytest.mark.parametrize("suffix", ["", "/", "/v1"])
def test_deepseek_messages_catalog_and_reply(monkeypatch, suffix) -> None:
    from rill.config.model_probe import check_provider

    calls = []

    def send(session, method, url, **kwargs):
        calls.append((method, url, kwargs))
        body = ({"data": [{"id": "deepseek-flash"}]} if method == "GET"
                else {"content": [{"type": "text", "text": "OK"}]})
        response = requests.Response()
        response.status_code = 200
        response._content_consumed = True
        response._content = json.dumps(body).encode()
        return response

    monkeypatch.setattr(requests.Session, "request", send)
    opts = dict(base="https://api.deepseek.com/anthropic" + suffix, protocol="anthropic", key="fixture")
    assert check_provider(model=None, **opts)["models"] == ["deepseek-flash"]
    assert calls[0][:2] == ("GET", "https://api.deepseek.com/models")
    assert calls[0][2]["headers"]["Authorization"] == "Bearer fixture"
    assert "x-api-key" not in calls[0][2]["headers"]
    assert check_provider(model="deepseek-flash", **opts)["latency_ms"] >= 1
    assert calls[1][:2] == ("POST", "https://api.deepseek.com/anthropic/v1/messages")
    assert calls[1][2]["headers"]["x-api-key"] == "fixture"
    assert "Authorization" not in calls[1][2]["headers"]
    assert calls[1][2]["json"]["thinking"] == {"type": "disabled"}
    opts["base"] = "https://example.invalid/anthropic"
    check_provider(model=None, **opts)
    assert calls[2][1] == "https://example.invalid/anthropic/v1/models"

def test_combined_delivery_request_roundtrip_in_worker(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from rill.service.worker import AutomationQueue
    from rill.workbench.app import create_workbench_app

    home = tmp_path / "home"
    _register_offline_free(home, tmp_path)
    svc = RillService(home=home)
    app = create_workbench_app(service=svc)
    monkeypatch.setattr(AutomationQueue, "_launch", lambda self, tid: {"task_id": tid, "status": "pending"})
    check = {"kind": "json_schema", "path": "list.json", "min_items": 100, "nonempty_list_keys": ["rows"]}
    body = {"task": "Prepare a report", "workdir": str(tmp_path), "provider": "offline-free",
            "kind": "campaign", "profile": "neutral", "interaction_mode": "autonomous", "max_total_cost": 0}
    with _live_workbench_server(app) as base:
        url = base + "/api/v1/tasks"
        bad = requests.post(url, json={**body, "delivery_checks": [{**check, "min_items": 1.5}]}, timeout=5)
        assert bad.status_code == 422
        assert svc.store.list_tasks() == []
        checks = [check, {"kind": "human_review"}]
        good = requests.post(url, json={**body, "delivery_checks": checks}, timeout=5)
        assert good.status_code == 201
        plan = AutomationQueue(RillService(home=home))._plan(good.json()["task_id"])
        assert plan.req.delivery_checks == checks
        rules = plan.exec_cfg.goal_criteria
        assert rules[0].min_items == 100 and rules[0].nonempty_list_keys == ["rows"]
        assert rules[1].kind == "human_review"
