"""Model Tiering Router & Provider Rate-Limit Guard.

1. RateLimitGuard: Serializes requests to concurrency-sensitive endpoints (like Zhipu GLM,
   which throttles parallel calls) and enforces minimum pacing intervals.
2. TierRouterModule: Dynamically adjusts `reasoning_effort` (and optionally model/endpoint)
   between fast recon turns and deep analysis / stuck-recovery turns to cut token cost.
"""
from __future__ import annotations

import threading
import time
from typing import Any


class RateLimitGuard:
    """Process-local concurrency and pacing guard (especially for GLM)."""

    _locks: dict[str, threading.Semaphore] = {}
    _last_ts: dict[str, float] = {}
    _meta_lock = threading.Lock()

    @classmethod
    def acquire_slot(cls, provider_key: str, *, max_concurrency: int = 1, min_interval_s: float = 0.0) -> None:
        with cls._meta_lock:
            sem = cls._locks.get(provider_key)
            if sem is None:
                sem = threading.Semaphore(max_concurrency)
                cls._locks[provider_key] = sem
        sem.acquire()
        if min_interval_s > 0:
            with cls._meta_lock:
                prev = cls._last_ts.get(provider_key, 0.0)
                wait = min_interval_s - (time.monotonic() - prev)
                if wait > 0:
                    time.sleep(wait)
                cls._last_ts[provider_key] = time.monotonic()

    @classmethod
    def release_slot(cls, provider_key: str) -> None:
        with cls._meta_lock:
            sem = cls._locks.get(provider_key)
        if sem is not None:
            sem.release()


class TierRouterModule:
    """Routes recon turns to low/medium reasoning effort and escalates on deep turns or stagnation."""

    def __init__(
        self,
        *,
        recon_turns: int = 1,
        recon_effort: str = "low",
        deep_effort: str = "high",
        recon_model: str | None = None,
        deep_model: str | None = None,
        stuck_guard: Any | None = None,
        glm_pacing_s: float = 1.5,
    ) -> None:
        self.recon_turns = recon_turns
        self.recon_effort = recon_effort
        self.deep_effort = deep_effort
        self.recon_model = recon_model
        self.deep_model = deep_model
        self.stuck_guard = stuck_guard
        self.glm_pacing_s = glm_pacing_s
        self.escalations = 0
        self._last_glm_call = 0.0
        self._base_effort: str | None = None

    def select_model(self, agent: Any) -> dict[str, Any] | None:
        turn = int((agent.meta or {}).get("turn", 0))
        api_base = str(agent.cfg.get("api_base") or "")
        model = str(agent.cfg.get("model") or "")
        if self._base_effort is None:
            self._base_effort = str(agent.cfg.get("reasoning_effort") or "medium")

        # Pacing guard for Zhipu / GLM endpoints to prevent 429 rate-limit bursts
        if "bigmodel.cn" in api_base or "z.ai" in api_base or model.lower().startswith("glm-"):
            now_t = time.monotonic()
            wait = self.glm_pacing_s - (now_t - self._last_glm_call)
            if wait > 0 and self._last_glm_call > 0:
                time.sleep(wait)
            self._last_glm_call = time.monotonic()

        stuck = bool(self.stuck_guard and getattr(self.stuck_guard, "stuck_triggered", False))
        overrides: dict[str, Any] = {}

        # Fast low-effort recon for initial file/radar discovery turns, then restore base effort
        # (escalating to deep_effort only on stagnation or explicit deep_model).
        if stuck or (self.deep_model and turn > self.recon_turns):
            if agent.cfg.get("reasoning_effort") != self.deep_effort:
                self.escalations += 1
            overrides["reasoning_effort"] = self.deep_effort
            if self.deep_model:
                overrides["model"] = self.deep_model
        elif turn <= self.recon_turns and self.recon_turns > 0:
            overrides["reasoning_effort"] = self.recon_effort
            if self.recon_model:
                overrides["model"] = self.recon_model
        elif agent.cfg.get("reasoning_effort") != self._base_effort:
            overrides["reasoning_effort"] = self._base_effort

        return overrides or None
