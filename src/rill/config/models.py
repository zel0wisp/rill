"""User-extensible Model & Provider Registry (`~/.rill/models.json`).

Allows users to add any OpenAI-compatible or Anthropic-compatible model endpoint
(DeepSeek, GLM, Qwen, Kimi, OpenRouter, Ollama, vLLM, private enterprise gateways)
with explicit provenance (`builtin | user | workspace`), optional per-1M token pricing
for accurate `BudgetLedger` USD accounting, and concurrency guardrails.
"""
from __future__ import annotations

import json
import os
import stat
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from rill.config.settings import TrustStore, _atomic_write_json, _load_json_dict, get_rill_home

SUPPORTED_PROTOCOLS: tuple[str, ...] = ("openai-chat", "openai-responses", "anthropic")


@dataclass
class ModelProfile:
    alias: str
    model: str
    api_base: str
    protocol: str = "openai-chat"  # "openai-chat" | "openai-responses" | "anthropic"
    api_key_env: str = ""
    credential_ref: str = ""  # optional key name inside ~/.rill/credentials.json
    pricing_per_1m: dict[str, float] | None = None  # {"input": USD, "cached_input": USD, "output": USD}
    max_concurrency: int = 3
    default_effort: str = "medium"
    source: str = "user"  # "builtin" | "user" | "workspace"
    description: str = ""

    def pricing_per_token(self) -> dict[str, float] | None:
        if not isinstance(self.pricing_per_1m, dict):
            return None
        inp = float(self.pricing_per_1m.get("input", 0.0))
        cached = float(self.pricing_per_1m.get("cached_input", inp))
        out = float(self.pricing_per_1m.get("output", 0.0))
        if inp == 0.0 and cached == 0.0 and out == 0.0:
            return None
        return {
            "input": inp / 1_000_000.0,
            "cached_input": cached / 1_000_000.0,
            "output": out / 1_000_000.0,
        }

    def to_public_dict(self, *, key_configured: bool = False) -> dict[str, Any]:
        d = asdict(self)
        d["key_configured"] = key_configured
        return d


BUILTIN_MODELS: dict[str, ModelProfile] = {
    "deepseek": ModelProfile(
        alias="deepseek",
        model="deepseek-v4-flash",
        api_base="https://api.deepseek.com/v1",
        protocol="openai-chat",
        api_key_env="DEEPSEEK_API_KEY",
        pricing_per_1m={"input": 0.28, "cached_input": 0.028, "output": 0.42},
        max_concurrency=3,
        default_effort="medium",
        source="builtin",
        description="DeepSeek Chat (OpenAI-compatible)",
    ),
    "glm": ModelProfile(
        alias="glm",
        model="glm-5.3-flash",
        api_base="https://open.bigmodel.cn/api/paas/v4",
        protocol="openai-chat",
        api_key_env="ZHIPU_API_KEY",
        pricing_per_1m={"input": 0.11, "cached_input": 0.032, "output": 0.39},
        max_concurrency=1,
        default_effort="medium",
        source="builtin",
        description="Zhipu BigModel GLM (auto concurrency=1 guard)",
    ),
    "openai": ModelProfile(
        alias="openai",
        model="gpt-6-sol",
        api_base="https://api.openai.com/v1",
        protocol="openai-responses",
        api_key_env="OPENAI_API_KEY",
        max_concurrency=3,
        default_effort="medium",
        source="builtin",
        description="OpenAI Responses API",
    ),
    "anthropic": ModelProfile(
        alias="anthropic",
        model="claude-sonnet-4-6",
        api_base="https://api.anthropic.com",
        protocol="anthropic",
        api_key_env="ANTHROPIC_API_KEY",
        max_concurrency=3,
        default_effort="medium",
        source="builtin",
        description="Anthropic Messages API",
    ),
}


def _profile_from_dict(alias: str, raw: dict[str, Any], *, source: str) -> ModelProfile:
    proto = str(raw.get("protocol") or raw.get("provider") or "openai-chat")
    if proto not in SUPPORTED_PROTOCOLS:
        raise ValueError(f"Unsupported protocol {proto!r} for model {alias!r}; expected one of {SUPPORTED_PROTOCOLS}")
    pricing = raw.get("pricing_per_1m")
    if pricing is not None and not isinstance(pricing, dict):
        pricing = None
    return ModelProfile(
        alias=alias,
        model=str(raw.get("model") or alias),
        api_base=str(raw.get("api_base") or "").rstrip("/"),
        protocol=proto,
        api_key_env=str(raw.get("api_key_env") or ""),
        credential_ref=str(raw.get("credential_ref") or ""),
        pricing_per_1m={k: float(v) for k, v in pricing.items() if k in ("input", "cached_input", "output")} if pricing else None,
        max_concurrency=max(1, int(raw.get("max_concurrency", 3))),
        default_effort=str(raw.get("default_effort") or "medium"),
        source=source,
        description=str(raw.get("description") or ""),
    )


class ModelRegistry:
    """Manages built-in, user-defined, and trusted workspace model definitions."""

    def __init__(self, *, home: Path | None = None, workspace: Path | None = None) -> None:
        self.home = Path(home) if home is not None else get_rill_home()
        self.workspace = Path(workspace) if workspace is not None else None
        self.models_path = self.home / "models.json"
        self.credentials_path = self.home / "credentials.json"
        self.trust = TrustStore(self.home / "trust.json")

    def _load_user_store(self) -> dict[str, Any]:
        data = _load_json_dict(self.models_path)
        if not isinstance(data.get("models"), dict):
            data["models"] = {}
        return data

    def _load_credentials(self) -> dict[str, str]:
        raw = _load_json_dict(self.credentials_path)
        return {str(k): str(v) for k, v in raw.items() if isinstance(v, str)}

    def save_credential(self, ref: str, secret_value: str) -> None:
        """Store an API key locally under `~/.rill/credentials.json` (never inside a workspace)."""
        creds = self._load_credentials()
        creds[ref] = secret_value
        _atomic_write_json(self.credentials_path, creds)
        try:
            os.chmod(self.credentials_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass

    def resolve_api_key(self, profile: ModelProfile) -> str | None:
        if profile.api_key_env:
            val = os.environ.get(profile.api_key_env, "").strip()
            if val:
                return val
        if profile.credential_ref:
            val = self._load_credentials().get(profile.credential_ref, "").strip()
            if val:
                return val
        return None

    def list_models(self, *, include_untrusted_workspace: bool = False) -> dict[str, ModelProfile]:
        result: dict[str, ModelProfile] = {k: v for k, v in BUILTIN_MODELS.items()}
        user_store = self._load_user_store()
        for alias, raw in user_store["models"].items():
            if isinstance(raw, dict):
                result[alias] = _profile_from_dict(alias, raw, source="user")

        if self.workspace is not None:
            ws_path = self.workspace / ".rill" / "models.json"
            ws_trusted = self.trust.is_trusted(self.workspace, "models")
            if ws_path.is_file() and (ws_trusted or include_untrusted_workspace):
                ws_data = _load_json_dict(ws_path)
                for alias, raw in (ws_data.get("models") or {}).items():
                    if isinstance(raw, dict):
                        src = "workspace" if ws_trusted else "workspace(untrusted)"
                        result[alias] = _profile_from_dict(alias, raw, source=src)
        return result

    def get_default_alias(self) -> str:
        user_store = self._load_user_store()
        default = str(user_store.get("default") or "").strip()
        models = self.list_models()
        if default and default in models:
            return default
        return "deepseek"

    def set_default(self, alias: str) -> str:
        models = self.list_models()
        if alias not in models:
            raise KeyError(f"Unknown model alias {alias!r}. Available: {sorted(models)}")
        store = self._load_user_store()
        store["default"] = alias
        _atomic_write_json(self.models_path, store)
        return alias

    def get(self, alias: str) -> ModelProfile | None:
        key = alias.strip()
        if key == "bigmodel":
            key = "glm"
        models = self.list_models()
        if key in models:
            return models[key]
        # Also allow lookup by exact underlying model ID
        for prof in models.values():
            if prof.model == key:
                return prof
        return None

    def add_model(
        self,
        *,
        alias: str,
        model: str,
        api_base: str,
        protocol: str = "openai-chat",
        api_key_env: str = "",
        api_key_value: str | None = None,
        pricing_per_1m: dict[str, float] | None = None,
        max_concurrency: int = 3,
        default_effort: str = "medium",
        description: str = "",
        set_as_default: bool = False,
    ) -> ModelProfile:
        alias = alias.strip()
        if not alias:
            raise ValueError("Model alias cannot be empty")
        if protocol not in SUPPORTED_PROTOCOLS:
            raise ValueError(f"Unsupported protocol {protocol!r}; expected one of {SUPPORTED_PROTOCOLS}")
        if not api_base.strip().startswith(("http://", "https://")):
            raise ValueError("api_base must start with http:// or https://")

        cred_ref = ""
        if api_key_value:
            cred_ref = f"model:{alias}"
            self.save_credential(cred_ref, api_key_value.strip())

        prof = ModelProfile(
            alias=alias,
            model=model.strip(),
            api_base=api_base.strip().rstrip("/"),
            protocol=protocol,
            api_key_env=api_key_env.strip(),
            credential_ref=cred_ref,
            pricing_per_1m=pricing_per_1m,
            max_concurrency=max(1, int(max_concurrency)),
            default_effort=default_effort,
            source="user",
            description=description.strip(),
        )
        store = self._load_user_store()
        record = asdict(prof)
        record.pop("source", None)
        record.pop("alias", None)
        store["models"][alias] = record
        if set_as_default:
            store["default"] = alias
        _atomic_write_json(self.models_path, store)
        return prof

    def remove_model(self, alias: str) -> bool:
        store = self._load_user_store()
        if alias not in store["models"]:
            return False
        del store["models"][alias]
        if store.get("default") == alias:
            store["default"] = "deepseek"
        _atomic_write_json(self.models_path, store)
        return True

    def test_model(self, alias: str, *, timeout_s: float = 15.0) -> dict[str, Any]:
        """Run a minimal connectivity probe against a configured model endpoint."""
        prof = self.get(alias)
        if prof is None:
            return {"ok": False, "alias": alias, "error": f"Unknown model alias: {alias!r}"}
        key = self.resolve_api_key(prof)
        headers: dict[str, str] = {"Content-Type": "application/json", "User-Agent": "rill-model-test/0.1"}
        if prof.protocol == "anthropic":
            url = f"{prof.api_base}/v1/messages"
            if key:
                headers["x-api-key"] = key
            headers["anthropic-version"] = "2023-06-01"
            payload: dict[str, Any] = {
                "model": prof.model,
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "Reply with OK"}],
            }
        else:
            url = f"{prof.api_base}/chat/completions"
            if key:
                headers["Authorization"] = f"Bearer {key}"
            payload = {
                "model": prof.model,
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "Reply with OK"}],
            }

        t0 = time.monotonic()
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return {
                    "ok": True,
                    "alias": prof.alias,
                    "model": prof.model,
                    "api_base": prof.api_base,
                    "http_status": resp.status,
                    "latency_ms": round((time.monotonic() - t0) * 1000, 1),
                    "preview": raw[:200],
                }
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:240]
            return {
                "ok": False,
                "alias": prof.alias,
                "model": prof.model,
                "api_base": prof.api_base,
                "http_status": exc.code,
                "latency_ms": round((time.monotonic() - t0) * 1000, 1),
                "error": detail or str(exc),
            }
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return {
                "ok": False,
                "alias": prof.alias,
                "model": prof.model,
                "api_base": prof.api_base,
                "latency_ms": round((time.monotonic() - t0) * 1000, 1),
                "error": str(exc),
            }
