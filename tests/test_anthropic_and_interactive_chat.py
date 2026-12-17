"""End-to-end offline tests for the Anthropic SDK runtime path and interactive multi-turn chat.

Spins up a real local mock Anthropic Messages HTTP/SSE server (`127.0.0.1:0`) to verify:
  1. `anthropic` SDK is installed and works end-to-end through `RillService` -> `run_agent` -> `Agent` -> `Anthropic.send()`.
  2. Model probe (`discover` / `test`) normalizes saved Anthropic `/v1` URLs cleanly and uses >= 256 probe token cap.
  3. Multi-turn conversational follow-ups via `POST /api/v1/tasks/{task_id}/messages` preserve `transcript.json` history,
     stream `chat.user_message` / `chat.assistant_delta` / `chat.assistant_message` over SSE, and support live mid-turn queueing.
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

import pytest
import requests

from rill.config.models import ModelRegistry
from rill.service import RillService, TaskRequest


@contextlib.contextmanager
def _mock_anthropic_server(*, complete_after: int | None = None) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """Run a local mock Anthropic Messages API server supporting both JSON probes and SSE streams."""
    recorded_requests: list[dict[str, Any]] = []
    turn_counter = [0]

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if urlsplit(self.path).path.rstrip("/") == "/v1/models":
                body = json.dumps({
                    "data": [{"id": "claude-sonnet-4-6"}, {"id": "claude-haiku-4-5"}],
                    "has_more": False,
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            req_body = json.loads(raw.decode("utf-8"))
            recorded_requests.append({
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": req_body,
            })

            if urlsplit(self.path).path.rstrip("/") != "/v1/messages":
                self.send_response(404)
                self.end_headers()
                return

            if not req_body.get("stream"):
                # Non-streaming probe (`POST /api/v1/models/test`)
                resp = json.dumps({
                    "id": "msg_probe_1",
                    "type": "message",
                    "role": "assistant",
                    "model": req_body.get("model", "claude-sonnet-4-6"),
                    "content": [{"type": "text", "text": "OK"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 2},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return

            # Streaming Anthropic Messages SSE response (consumed by real `anthropic` SDK!)
            turn_counter[0] += 1
            n = turn_counter[0]
            msg_count = len(req_body.get("messages") or [])
            if n == 1:
                chunks = ["你好！", "我是 Rill，", "已收到你的第一条消息。"]
            else:
                chunks = ["收到你的追问！", f"当前上下文共包含 {msg_count} 条历史消息，", "我们可以继续对话。"]

            if complete_after and n >= complete_after:
                chunks.append("\n[CAMPAIGN_COMPLETE]")
            events = [
                ("message_start", {
                    "type": "message_start",
                    "message": {
                        "id": f"msg_turn_{n}",
                        "type": "message",
                        "role": "assistant",
                        "model": req_body.get("model", "claude-sonnet-4-6"),
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 25 * n, "output_tokens": 1},
                    },
                }),
                ("content_block_start", {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                }),
            ]
            for piece in chunks:
                events.append(("content_block_delta", {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": piece},
                }))
            events.extend([
                ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                ("message_delta", {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 18},
                }),
                ("message_stop", {"type": "message_stop"}),
            ])

            payload = "".join(
                f"event: {ev_name}\ndata: {json.dumps(ev_data, ensure_ascii=False)}\n\n"
                for ev_name, ev_data in events
            ).encode("utf-8")

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{port}", recorded_requests
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3.0)


@contextlib.contextmanager
def _live_workbench(app) -> Iterator[str]:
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
    while time.monotonic() < deadline:
        try:
            if requests.get(f"{base_url}/api/v1/health", timeout=0.5).status_code == 200:
                break
        except requests.RequestException:
            time.sleep(0.05)
    try:
        yield base_url
    finally:
        server.should_exit = True
        th.join(timeout=5.0)
        sock.close()


def test_anthropic_sdk_end_to_end_probe_and_multi_turn_workbench_chat(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("fastapi")
    import anthropic  # Verify official anthropic SDK is present as a core dependency
    assert getattr(anthropic, "__version__", "")

    from rill.workbench import create_workbench_app

    home = tmp_path / "rill_home"
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))

    with _mock_anthropic_server() as (mock_base, recorded):
        # Register an Anthropic model WITH trailing /v1 (simulating a CLI-added endpoint)
        reg = ModelRegistry(home=home, workspace=ws)
        reg.add_model(
            alias="mock-claude",
            model="claude-sonnet-4-6",
            api_base=f"{mock_base}/v1",
            protocol="anthropic",
            api_key_value="test-anthropic-key-123",
            free=True,
            set_as_default=True,
        )

        svc = RillService(home=home)
        app = create_workbench_app(service=svc)

        with _live_workbench(app) as wb_url:
            # 1. Probe discover & test using saved_alias must work even when stored URL had `/v1`
            disc = requests.post(
                f"{wb_url}/api/v1/models/discover",
                json={"api_base": f"{mock_base}/v1", "protocol": "anthropic", "saved_alias": "mock-claude"},
                timeout=10,
            )
            assert disc.status_code == 200, disc.text
            assert "claude-sonnet-4-6" in disc.json()["models"]

            probe = requests.post(
                f"{wb_url}/api/v1/models/test",
                json={
                    "api_base": f"{mock_base}/v1",
                    "protocol": "anthropic",
                    "saved_alias": "mock-claude",
                    "model": "claude-sonnet-4-6",
                },
                timeout=10,
            )
            assert probe.status_code == 200, probe.text
            assert probe.json()["latency_ms"] >= 1
            # Verify reasoning-friendly 256-token probe cap was sent
            assert recorded[-1]["body"]["max_tokens"] == 256

            # 2. Start Turn 1 through Workbench POST /api/v1/tasks (exercises REAL anthropic SDK streaming!)
            created = requests.post(
                f"{wb_url}/api/v1/tasks",
                json={
                    "task": "你好 Rill，请做个简短问候。",
                    "workdir": str(ws),
                    "profile": "neutral",
                    "provider": "mock-claude",
                    "sandbox": "local",
                    "max_turns": 4,
                    "max_total_cost": 0.0,
                    "enable_goal_tool": False,
                    "settlement_enabled": False,
                },
                timeout=10,
            )
            assert created.status_code == 201, created.text
            tid = created.json()["task_id"]

            rec1 = svc.wait_task(tid, timeout_s=15.0)
            assert rec1 is not None and rec1.status == "completed", f"turn1 failed: {rec1}"

            evs1 = requests.get(f"{wb_url}/api/v1/tasks/{tid}/events", timeout=5).json()["events"]
            user_msgs1 = [e["payload"]["text"] for e in evs1 if e["type"] == "chat.user_message"]
            asst_msgs1 = [e["payload"]["text"] for e in evs1 if e["type"] == "chat.assistant_message"]
            deltas1 = "".join(e["payload"]["delta"] for e in evs1 if e["type"] == "chat.assistant_delta")
            assert user_msgs1 == ["你好 Rill，请做个简短问候。"]
            assert any("我是 Rill" in m for m in asst_msgs1)
            assert "我是 Rill" in deltas1

            # 3. Send Turn 2 conversational follow-up via POST /api/v1/tasks/{tid}/messages
            followup = requests.post(
                f"{wb_url}/api/v1/tasks/{tid}/messages",
                json={"message": "继续聊聊，你记得刚才说了什么吗？"},
                timeout=10,
            )
            assert followup.status_code == 200, followup.text
            assert followup.json()["mode"] == "followup_started"

            rec2 = svc.wait_task(tid, timeout_s=15.0)
            assert rec2 is not None and rec2.status == "completed", f"turn2 failed: {rec2}"

            # Verify Turn 2 preserved multi-turn transcript history on the wire!
            stream_calls = [r for r in recorded if r["body"].get("stream")]
            assert len(stream_calls) >= 2
            assert len(stream_calls[-1]["body"]["messages"]) >= 3

            evs2 = requests.get(f"{wb_url}/api/v1/tasks/{tid}/events", timeout=5).json()["events"]
            user_msgs2 = [e["payload"]["text"] for e in evs2 if e["type"] == "chat.user_message"]
            asst_msgs2 = [e["payload"]["text"] for e in evs2 if e["type"] == "chat.assistant_message"]
            assert len(user_msgs2) == 2
            assert user_msgs2[1] == "继续聊聊，你记得刚才说了什么吗？"
            assert len(asst_msgs2) >= 2
            assert "收到你的追问" in asst_msgs2[-1]
            # Strict monotonic seq across reopened conversation
            seqs = [e["seq"] for e in evs2]
            assert seqs == list(range(1, len(evs2) + 1))


def test_external_automation_reaches_review_after_workbench_disconnect(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    from rill.workbench import create_workbench_app

    home, ws = tmp_path / "home", tmp_path / "reports"
    ws.mkdir()
    with _mock_anthropic_server(complete_after=1) as (endpoint, calls):
        ModelRegistry(home=home, workspace=ws).add_model(
            alias="offline", model="claude-sonnet-4-6", api_base=endpoint + "/v1",
            protocol="anthropic", api_key_value="offline-fixture", free=True,
        )
        with _live_workbench(create_workbench_app(home=home)) as base:
            created = requests.post(f"{base}/api/v1/tasks", json={
                "interaction_mode": "autonomous", "kind": "campaign",
                "task": "Draft a greeting", "workdir": str(ws), "sandbox": "local",
                "profile": "neutral", "provider": "offline", "max_total_cost": 0, "max_waves": 1,
            }, timeout=10)
            assert created.status_code == 201, created.text
            tid = created.json()["task_id"]
        service = RillService(home=home)
        rec = service.wait_task(tid, timeout_s=60)
        assert rec.status == "waiting_approval", rec.status_reason
        assert rec.summary["executor_pid"] != os.getpid()
        assert len(calls) == 1
        assert service.accept_delivery(tid)["status"] == "completed"


def test_chat_rejects_unavailable_inbox_without_recording_message(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    from rill.workbench import create_workbench_app

    home = tmp_path / "home"
    ModelRegistry(home=home, workspace=tmp_path).add_model(
        alias="offline", model="demo", api_base="http://127.0.0.1:11434/v1", free=True,
    )
    started, ready, queued = threading.Event(), threading.Event(), threading.Event()
    finishing, release = threading.Event(), threading.Event()
    attached = threading.Event()
    messages = []

    class Inbox:
        def queue_message(self, text):
            messages.append(text)
            queued.set()

    def run(spec):
        started.set()
        assert ready.wait(10)
        spec.on_runtime_ready({"agent": Inbox()})
        attached.set()
        assert queued.wait(10)
        return {"status": "done", "reply": "Done"}

    service = RillService(home=home, run_executor=run)
    with _live_workbench(create_workbench_app(service=service)) as base:
        task = service.start_task(TaskRequest(task="Report", workdir=tmp_path, profile="neutral",
                                              provider="offline", max_total_cost=0))
        tid = task["task_id"]
        url = f"{base}/api/v1/tasks/{tid}/messages"

        def pause_cleanup(event):
            if event.type == "task.completed":
                finishing.set()
                release.wait(10)

        bus = service._get_event_bus(tid)
        token = bus.subscribe(pause_cleanup)
        try:
            assert started.wait(5)
            early = requests.post(url, json={"message": "retry me"}, timeout=5)
            assert early.status_code == 409
            ready.set()
            # Wait for the runtime to attach the inbox before retrying the same draft.
            assert attached.wait(5)
            retry = requests.post(url, json={"message": "retry me"}, timeout=5)
            assert retry.status_code == 200 and retry.json()["delivered_live"]
            assert finishing.wait(5)
            late = requests.post(url, json={"message": "after completion"}, timeout=5)
            assert late.status_code == 409
        finally:
            ready.set()
            queued.set()
            release.set()
            bus.unsubscribe(token)
            service.wait_task(tid, timeout_s=5)
        assert messages == ["retry me"]
        assert [e.payload["text"] for e in bus.read_since(event_types={"chat.user_message"})] == [
            "Report", "retry me",
        ]


def test_send_message_live_queues_when_task_is_running(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "rill_home"
    ws = tmp_path / "repo"
    ws.mkdir()
    monkeypatch.setenv("RILL_HOME", str(home))
    ModelRegistry(home=home, workspace=ws).add_model(
        alias="offline-free",
        model="demo",
        api_base="http://127.0.0.1:11434/v1",
        free=True,
        set_as_default=True,
    )

    started = threading.Event()
    got_live = threading.Event()
    queued: list[str] = []

    class _FakeAgent:
        def queue_message(self, text: str) -> None:
            queued.append(text)
            got_live.set()

    def slow_run(spec):
        if spec.on_runtime_ready:
            spec.on_runtime_ready({"cancel_cb": got_live.set, "team_manager": None, "agent": _FakeAgent()})
        started.set()
        assert got_live.wait(timeout=5.0)
        return {"status": "done", "exit_code": 0, "turns": 2, "cost_usd": 0.0, "cost_known": True, "reply": f"已收到：{queued[0]}"}

    svc = RillService(home=home, run_executor=slow_run)
    info = svc.start_task(TaskRequest(
        task="开始排查",
        workdir=ws,
        profile="neutral",
        provider="offline-free",
        max_total_cost=0.0,
    ))
    tid = info["task_id"]
    assert started.wait(timeout=3.0)

    res = svc.send_message(tid, "顺便检查一下 parser.c")
    assert res["ok"] is True
    assert res["mode"] == "queued_live"
    assert res["delivered_live"] is True

    final_rec = svc.wait_task(tid, timeout_s=5.0)
    assert final_rec is not None and final_rec.status == "completed"
    assert queued == ["顺便检查一下 parser.c"]
    evs = svc.store.get_events(tid)
    assert [e.payload["text"] for e in evs if e.type == "chat.user_message"] == ["开始排查", "顺便检查一下 parser.c"]
    assert [e.payload["text"] for e in evs if e.type == "chat.assistant_message"] == ["已收到：顺便检查一下 parser.c"]
