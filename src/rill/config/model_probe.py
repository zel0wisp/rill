"""Short, explicit provider checks. Never return provider response bodies or credentials."""
from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import urlsplit

import requests


def normalize_base(value: str, protocol: str) -> str:
    base = value.strip().rstrip("/")
    try:
        parsed = urlsplit(base)
        valid = (parsed.scheme in {"https", "http"} and parsed.hostname
                 and parsed.username is None and not parsed.query and not parsed.fragment
                 and parsed.port != 0 and "\\" not in base and not any(c.isspace() for c in base))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("请填写完整的 HTTP(S) 接口地址，不要包含账号、参数或片段。")
    if protocol == "anthropic" and base.endswith("/v1"):
        return base[:-3]
    return base


def _has_reply(protocol: str, body: dict[str, Any]) -> bool:
    def nonempty(value: Any) -> bool:
        return isinstance(value, str) and bool(value.strip())

    def items(value: Any) -> list[dict[str, Any]]:
        return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []

    if protocol == "anthropic":
        return any(nonempty(row.get("text")) for row in items(body.get("content")))
    if protocol == "openai-responses":
        return nonempty(body.get("output_text")) or any(
            nonempty(block.get("text")) for row in items(body.get("output"))
            for block in items(row.get("content")) if block.get("type") == "output_text"
        )
    return any(
        isinstance(row.get("message"), dict) and nonempty(row["message"].get("content"))
        for row in items(body.get("choices"))
    )


def check_provider(*, base: str, protocol: str, key: str, model: str | None) -> dict[str, Any]:
    """GET the model catalog or time one bounded, non-streaming reply."""
    base = normalize_base(base, protocol)
    headers = {"Accept": "application/json"}
    deepseek_messages = protocol == "anthropic" and base == "https://api.deepseek.com/anthropic"
    if deepseek_messages and model is None:
        # DeepSeek serves its catalog on the standard API, even for Messages clients.
        base = "https://api.deepseek.com"
        if key:
            headers["Authorization"] = "Bearer " + key
    elif protocol == "anthropic":
        base += "/v1"
        headers["anthropic-version"] = "2023-06-01"
        if key:
            headers["x-api-key"] = key
    elif key:
        headers["Authorization"] = "Bearer " + key
    url = base + "/models"
    payload = None
    if model is not None:
        if not model.strip():
            raise ValueError("请先选择或填写模型 ID。")
        prompt = "Reply with OK."
        if protocol == "openai-responses":
            url = base + "/responses"
            payload = {"model": model, "input": prompt, "max_output_tokens": 256, "store": False}
        else:
            url = base + ("/messages" if protocol == "anthropic" else "/chat/completions")
            native_chat = protocol == "openai-chat" and urlsplit(base).hostname == "api.openai.com"
            limit = "max_completion_tokens" if native_chat else "max_tokens"
            payload = {"model": model, limit: 256, "messages": [{"role": "user", "content": prompt}]}

        if deepseek_messages:
            # Leave room for a visible reply within the small probe token cap.
            payload["thinking"] = {"type": "disabled"}

    started = time.monotonic()
    timeout = 30 if payload else 12
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.request(
                "POST" if payload else "GET", url, headers=headers, json=payload,
                timeout=(5, timeout), allow_redirects=False, stream=True,
            ) as response:
                code = response.status_code
                if not 200 <= code < 300:
                    reason = {
                        401: "请检查 API 密钥", 403: "请检查模型访问权限",
                        404: "请检查接口地址和模型 ID" if payload else "此地址不提供模型列表，可手动输入 ID",
                        429: "请求过于频繁或额度不足",
                    }.get(code, "请检查地址、协议和模型是否匹配")
                    raise ValueError(f"HTTP {code} · {reason}")
                buf = bytearray()
                for chunk in response.iter_content(16384):
                    buf.extend(chunk)
                    if len(buf) > 2_097_152:
                        raise ValueError("响应过大，请手动输入模型 ID。")
                    if time.monotonic() - started > timeout:
                        raise requests.Timeout()
                elapsed = max(1, round((time.monotonic() - started) * 1000))
    except requests.Timeout:
        raise ValueError("请求超时，请稍后重试。") from None
    except (requests.RequestException, UnicodeError):
        raise ValueError("连接失败，请检查接口地址、密钥格式、网络或系统代理（探测默认直连）。") from None

    try:
        body = json.loads(buf)
    except (ValueError, RecursionError):
        raise ValueError("接口未返回有效 JSON，请检查 Base URL 和 API 格式。") from None
    if isinstance(body, dict) and body.get("error"):
        raise ValueError("供应商返回错误，请检查协议、权限及模型。")
    if payload:
        if not isinstance(body, dict) or not _has_reply(protocol, body):
            raise ValueError("未收到文本回复，请检查模型格式或推理输出限制。")
        return {"latency_ms": elapsed}

    rows = body.get("data", body.get("models")) if isinstance(body, dict) else body
    if not isinstance(rows, list):
        raise ValueError("无法识别模型列表，可手动输入模型 ID。")
    ids: set[str] = set()
    for item in rows:
        value = (item.get("id") or item.get("name")) if isinstance(item, dict) else item
        if isinstance(value, str) and value.strip() and len(value) <= 512 and (not key or key not in value):
            ids.add(value.strip())
    if not ids and rows:
        raise ValueError("未识别到有效模型 ID，可手动填写。")
    return {"models": sorted(ids, key=str.casefold), "latency_ms": elapsed,
            "has_more": bool(isinstance(body, dict) and body.get("has_more"))}
