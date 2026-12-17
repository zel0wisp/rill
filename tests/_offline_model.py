"""Offline OpenAI-compatible model server + worker test helpers (no network, no cost)."""
from __future__ import annotations

import contextlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable


def _sse_chunks(body: dict[str, Any], reply: dict[str, Any]) -> bytes:
    model = body.get("model") or "demo"
    content = reply.get("content")
    tool_calls = reply.get("tool_calls") or []
    inp = int(reply.get("input_tokens", 12))
    out = int(reply.get("output_tokens", 6))
    events: list[dict[str, Any]] = []
    if reply.get("reasoning"):
        events.append({"model": model, "choices": [{"index": 0, "delta": {"reasoning_content": str(reply["reasoning"])}, "finish_reason": None}]})
    if content:
        events.append({"model": model, "choices": [{"index": 0, "delta": {"role": "assistant", "content": str(content)}, "finish_reason": None}]})
    for i, tc in enumerate(tool_calls):
        events.append({"model": model, "choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": i, "id": tc.get("id") or f"call_{i}", "type": "function",
            "function": {"name": tc["name"], "arguments": json.dumps(tc.get("arguments") or {})},
        }]}, "finish_reason": None}]})
    events.append({
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if tool_calls else "stop"}],
        "usage": {
            "prompt_tokens": inp, "completion_tokens": out, "total_tokens": inp + out,
            "prompt_tokens_details": {"cached_tokens": int(reply.get("cached_tokens", 0))},
            **({"cost": float(reply["cost_usd"])} if "cost_usd" in reply else {}),
        },
    })
    raw = b""
    for ev in events:
        raw += b"data: " + json.dumps(ev, ensure_ascii=False).encode("utf-8") + b"\n\n"
    raw += b"data: [DONE]\n\n"
    return raw


class FakeModelServer:
    """Tiny OpenAI chat-completions compatible server for offline tests.

    ``handler(index, body) -> reply dict`` where index is the 1-based request number.
    Reply keys: ``content`` (str), ``tool_calls`` (list), ``status`` (HTTP error code),
    ``error`` (JSON error body), ``sleep`` (seconds to wait before replying), or
    ``hang`` (never reply until server stops).
    """

    def __init__(self, handler: Callable[[int, dict[str, Any]], dict[str, Any]] | None = None) -> None:
        self._handler = handler or (lambda _i, _b: {"content": "[CAMPAIGN_COMPLETE]"})
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self._release = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *_args: Any) -> None:  # silence test output
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:
                    body = {}
                with outer._lock:
                    outer.requests.append({"path": self.path, "body": body, "headers": dict(self.headers)})
                    idx = len(outer.requests)
                try:
                    reply = outer._handler(idx, body) or {}
                except Exception as exc:  # pragma: no cover - test-side failures
                    reply = {"status": 500, "error": str(exc)}
                if reply.get("hang"):
                    outer._release.wait(60)
                    reply = {**reply, "hang": False, "content": reply.get("content") or "[CAMPAIGN_COMPLETE]"}
                sleep_s = float(reply.get("sleep") or 0)
                if sleep_s > 0:
                    outer._release.wait(sleep_s)
                status = int(reply.get("status") or 200)
                if status != 200:
                    payload = json.dumps({"error": {"message": reply.get("error") or "failure", "type": "test_error"}}).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if body.get("stream", True):
                    payload = _sse_chunks(body, reply)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    try:
                        self.wfile.write(payload)
                        self.wfile.flush()
                    except OSError:
                        pass
                    return
                msg: dict[str, Any] = {"role": "assistant", "content": reply.get("content")}
                if reply.get("tool_calls"):
                    msg["tool_calls"] = [
                        {"id": tc.get("id") or f"call_{i}", "type": "function",
                         "function": {"name": tc["name"], "arguments": json.dumps(tc.get("arguments") or {})}}
                        for i, tc in enumerate(reply["tool_calls"])
                    ]
                payload = json.dumps({
                    "id": "chatcmpl-test", "model": body.get("model") or "demo",
                    "choices": [{"index": 0, "message": msg,
                                 "finish_reason": "tool_calls" if reply.get("tool_calls") else "stop"}],
                    "usage": {"prompt_tokens": int(reply.get("input_tokens", 12)),
                              "completion_tokens": int(reply.get("output_tokens", 6))},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="fake-model-server", daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"

    @property
    def count(self) -> int:
        with self._lock:
            return len(self.requests)

    def release(self) -> None:
        self._release.set()

    def start(self) -> "FakeModelServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._release.set()
        with contextlib.suppress(Exception):
            self._httpd.shutdown()
        with contextlib.suppress(Exception):
            self._httpd.server_close()

    def __enter__(self) -> "FakeModelServer":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()


def register_model(
    home: Path,
    workspace: Path,
    url: str,
    *,
    alias: str = "offline",
    free: bool = True,
    pricing_per_1m: dict[str, float] | None = None,
    set_default: bool = True,
    max_concurrency: int = 4,
) -> None:
    from rill.config.models import ModelRegistry

    workspace.mkdir(parents=True, exist_ok=True)
    ModelRegistry(home=home, workspace=workspace).add_model(
        alias=alias,
        model="demo",
        api_base=url,
        free=free,
        pricing_per_1m=None if free else (pricing_per_1m or {"input": 1.0, "output": 1.0}),
        max_concurrency=max_concurrency,
        set_as_default=set_default,
    )


def wait_for(predicate: Callable[[], Any], *, timeout: float = 30.0, interval: float = 0.1, message: str = "") -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        try:
            last = predicate()
            if last:
                return last
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s: {message or predicate!r} (last={last!r})")


def task_status(home: Path, task_id: str) -> str:
    from rill.core.lifecycle import TaskLifecycleStore
    from rill.service.store import TaskRegistryStore

    entry = TaskRegistryStore(home=home).get_entry(task_id)
    if not entry:
        return "missing"
    try:
        return TaskLifecycleStore(Path(entry["state_path"])).load().status
    except Exception:
        return "unreadable"
