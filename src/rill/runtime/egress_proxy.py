"""Stdlib-only HTTPS/HTTP allowlist egress proxy & Docker air-gap sidecar manager.

Enables true air-gapped Docker sandboxes for autonomous security auditing and fair benchmarking:
- The agent container runs on a Docker `--internal` network with ZERO direct internet routing
  (no DNS, no default gateway, raw sockets to public IPs fail physically).
- A lightweight sidecar container bridges the `--internal` network and external network, running
  this pure-stdlib HTTP/HTTPS CONNECT proxy that forwards ONLY explicitly allowlisted hostnames
  (e.g., the LLM API host and optional user-approved endpoints) on ports 80/443.
- Any attempt by the agent (via `git clone`, `curl`, `python`, etc.) to reach non-allowlisted
  hosts (GitHub, GitCode, Gitee, search engines, arbitrary IPs) is blocked with HTTP 403 and logged.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import select
import socket
import socketserver
import subprocess
import sys
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any


def _normalize_host(raw: str) -> str:
    h = raw.strip().lower().rstrip(".")
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    return h


def is_host_allowed(host: str, port: int, allowed_hosts: set[str], allowed_ports: set[int]) -> tuple[bool, str]:
    """Strict hostname + port allowlist check (blocks raw IPs, loopback, and non-listed domains)."""
    norm = _normalize_host(host)
    if not norm:
        return False, "empty host"
    if port not in allowed_ports:
        return False, f"port {port} not in {sorted(allowed_ports)}"
    # Always reject raw IP literals unless explicitly allowlisted
    try:
        ipaddress.ip_address(norm)
        if norm not in allowed_hosts:
            return False, f"raw IP {norm} not allowlisted"
    except ValueError:
        pass
    if norm in allowed_hosts:
        return True, "ok"
    return False, f"host {norm!r} not in allowlist"


def _relay_bidirectional(client_sock: socket.socket, upstream_sock: socket.socket, idle_timeout_s: float = 120.0) -> None:
    for s in (client_sock, upstream_sock):
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass
    socks = [client_sock, upstream_sock]
    try:
        while True:
            readable, _, errored = select.select(socks, [], socks, idle_timeout_s)
            if errored or not readable:
                break
            for s in readable:
                data = s.recv(65536)
                if not data:
                    return
                dst = upstream_sock if s is client_sock else client_sock
                dst.sendall(data)
    except OSError:
        pass


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _make_handler(allowed_hosts: set[str], allowed_ports: set[int]) -> type[BaseHTTPRequestHandler]:
    class AllowlistProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Suppress noisy access logs; explicit allow/block events are printed clearly
            return

        def _reject(self, target: str, reason: str) -> None:
            print(f"[egress-proxy] BLOCKED {target} ({reason})", file=sys.stderr, flush=True)
            body = f"403 Forbidden: blocked by Rill egress allowlist ({reason})\n".encode("utf-8")
            self.send_response(403, "Forbidden")
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def do_CONNECT(self) -> None:
            target = self.path.strip()
            if ":" in target:
                host, port_s = target.rsplit(":", 1)
                try:
                    port = int(port_s)
                except ValueError:
                    self._reject(target, "invalid port")
                    return
            else:
                host, port = target, 443

            ok, reason = is_host_allowed(host, port, allowed_hosts, allowed_ports)
            if not ok:
                self._reject(target, reason)
                return

            try:
                upstream = socket.create_connection((host, port), timeout=30.0)
            except OSError as exc:
                self.send_error(502, f"Upstream connect failed: {exc}")
                return

            try:
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self.wfile.flush()
                _relay_bidirectional(self.connection, upstream)
            finally:
                try:
                    upstream.close()
                except OSError:
                    pass

        def _handle_http(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            host = parsed.hostname or ""
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            ok, reason = is_host_allowed(host, port, allowed_hosts, allowed_ports)
            if not ok:
                self._reject(self.path, reason)
                return

            path_q = parsed.path or "/"
            if parsed.query:
                path_q += "?" + parsed.query
            content_len = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(content_len) if content_len > 0 else b""

            try:
                upstream = socket.create_connection((host, port), timeout=30.0)
            except OSError as exc:
                self.send_error(502, f"Upstream connect failed: {exc}")
                return

            try:
                req_lines = [f"{self.command} {path_q} HTTP/1.1"]
                for k, v in self.headers.items():
                    if k.lower() in ("proxy-connection", "connection"):
                        continue
                    req_lines.append(f"{k}: {v}")
                req_lines.append("Connection: close")
                raw_req = ("\r\n".join(req_lines) + "\r\n\r\n").encode("latin-1", errors="ignore") + body
                upstream.sendall(raw_req)
                while True:
                    chunk = upstream.recv(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                self.wfile.flush()
            except OSError:
                pass
            finally:
                try:
                    upstream.close()
                except OSError:
                    pass

        do_GET = _handle_http
        do_POST = _handle_http
        do_PUT = _handle_http
        do_DELETE = _handle_http
        do_HEAD = _handle_http
        do_PATCH = _handle_http
        do_OPTIONS = _handle_http

    return AllowlistProxyHandler


def serve_proxy(host: str, port: int, allowed_hosts: list[str], allowed_ports: list[int] | None = None) -> None:
    norm_hosts = {_normalize_host(h) for h in allowed_hosts if h.strip()}
    ports = set(allowed_ports or [80, 443])
    handler = _make_handler(norm_hosts, ports)
    print(
        f"[egress-proxy] listening on {host}:{port} | allowlist={sorted(norm_hosts)} | ports={sorted(ports)}",
        file=sys.stderr,
        flush=True,
    )
    with _ThreadingHTTPServer((host, port), handler) as srv:
        srv.serve_forever()


class DockerEgressProxy:
    """Manages an isolated `--internal` Docker network + allowlist sidecar proxy container."""

    def __init__(
        self,
        allowed_hosts: list[str],
        *,
        image: str = "python:3.12-slim",
        port: int = 8899,
    ) -> None:
        self.allowed_hosts = sorted({_normalize_host(h) for h in allowed_hosts if h.strip()})
        self.image = image
        self.port = port
        tag = uuid.uuid4().hex[:8]
        self.network_name = f"rill-airgap-{tag}"
        self.container_name = f"rill-proxy-{tag}"
        self.proxy_url = ""

    def start(self) -> tuple[str, str]:
        script_path = Path(__file__).resolve()
        # 1. Create air-gapped --internal network (zero direct internet routing)
        subprocess.run(
            ["docker", "network", "create", "--internal", self.network_name],
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
        try:
            # 2. Start sidecar proxy attached to default bridge (has external egress)
            cmd = [
                "docker", "run", "-d", "--rm",
                "--name", self.container_name,
                "-v", f"{script_path}:/opt/egress_proxy.py:ro",
                self.image,
                "python3", "/opt/egress_proxy.py",
                "--host", "0.0.0.0",
                "--port", str(self.port),
            ]
            for h in self.allowed_hosts:
                cmd.extend(["--allow", h])
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=30)

            # 3. Connect sidecar proxy to the air-gapped internal network
            subprocess.run(
                ["docker", "network", "connect", self.network_name, self.container_name],
                check=True,
                capture_output=True,
                text=True,
                timeout=20,
            )

            # 4. Resolve sidecar's IPv4 inside the --internal network (no external DNS needed by agent!)
            insp = subprocess.run(
                ["docker", "inspect", self.container_name],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )
            info = json.loads(insp.stdout)[0]
            nets = (info.get("NetworkSettings") or {}).get("Networks") or {}
            proxy_ip = str((nets.get(self.network_name) or {}).get("IPAddress") or "").strip()
            if not proxy_ip:
                raise RuntimeError(f"Failed to resolve sidecar IP on {self.network_name}")

            # 5. Brief readiness wait (confirm sidecar is still running and listening)
            time.sleep(0.8)
            chk = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Running}}", self.container_name],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if chk.stdout.strip().lower() != "true":
                logs = subprocess.run(["docker", "logs", self.container_name], capture_output=True, text=True, timeout=10)
                raise RuntimeError(f"Egress proxy container exited prematurely: {logs.stderr or logs.stdout}")

            self.proxy_url = f"http://{proxy_ip}:{self.port}"
            return self.network_name, self.proxy_url
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        subprocess.run(
            ["docker", "rm", "-f", self.container_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
        subprocess.run(
            ["docker", "network", "rm", self.network_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )

    def __enter__(self) -> tuple[str, str]:
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="egress_proxy", description="Rill allowlist-only HTTP/HTTPS proxy")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--allow", action="append", default=[], help="Allowlisted hostname (repeatable)")
    ap.add_argument("--port-allow", action="append", type=int, default=[], help="Allowed target port (default: 80, 443)")
    args = ap.parse_args(argv)
    serve_proxy(args.host, args.port, args.allow, args.port_allow or [80, 443])
    return 0


if __name__ == "__main__":
    sys.exit(main())
