"""Unified cross-call BudgetLedger (L1 mechanism).

Tracks settled cost, concurrent pre-call reservations, and unknown-pricing calls across
ALL callers (parent agent, sub-agents/team members, independent verifier, compactor)
in a single atomic file so reported totals can be reconciled entry-by-entry and unknown
pricing is never silently reported as $0.00.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class BudgetReservation:
    ok: bool
    reservation_id: str | None
    reason: str
    reserved_usd: float = 0.0


class BudgetLedger:
    """Thread-safe, file-backed unified budget & cost ledger."""

    _locks_guard = threading.Lock()
    _path_locks: dict[str, threading.Lock] = {}

    def __init__(
        self,
        path: Path,
        *,
        max_total_cost_usd: float | None = None,
        hard_limit: bool = True,
    ) -> None:
        if max_total_cost_usd is not None and float(max_total_cost_usd) < 0.0:
            raise ValueError("max_total_cost_usd cannot be negative")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = self._get_lock(self.path)
        with self._lock:
            if not self.path.exists():
                self._write({
                    "max_total_cost_usd": max_total_cost_usd,
                    "hard_limit": bool(hard_limit),
                    "settled_usd": 0.0,
                    "reserved_usd": 0.0,
                    "by_category": {},
                    "unknown_pricing_calls": 0,
                    "reservations": {},
                    "entries": [],
                })
            elif max_total_cost_usd is not None:
                data = self._read()
                if data.get("max_total_cost_usd") is None:
                    data["max_total_cost_usd"] = max_total_cost_usd
                    data["hard_limit"] = bool(hard_limit)
                    self._write(data)

    @classmethod
    def _get_lock(cls, path: Path) -> threading.Lock:
        key = str(path.resolve())
        with cls._locks_guard:
            if key not in cls._path_locks:
                cls._path_locks[key] = threading.Lock()
            return cls._path_locks[key]

    def _read(self) -> dict[str, Any]:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _write(self, data: dict[str, Any]) -> None:
        tmp = self.path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def reserve(
        self,
        category: str,
        *,
        estimated_usd: float = 0.0,
        actor: str = "",
        note: str = "",
    ) -> BudgetReservation:
        est = max(0.0, float(estimated_usd))
        with self._lock:
            data = self._read()
            cap = data.get("max_total_cost_usd")
            committed = float(data.get("settled_usd", 0.0)) + float(data.get("reserved_usd", 0.0))
            if cap is not None and data.get("hard_limit", True) and (committed + est > float(cap) + 1e-9):
                return BudgetReservation(
                    ok=False,
                    reservation_id=None,
                    reason=f"budget cap reached (settled+reserved=${committed:.4f} + est=${est:.4f} > cap=${float(cap):.4f})",
                )
            rid = uuid.uuid4().hex[:12]
            reservations = data.setdefault("reservations", {})
            reservations[rid] = {
                "category": category,
                "actor": actor,
                "estimated_usd": round(est, 6),
                "note": note,
                "created_at": round(time.time(), 3),
            }
            data["reserved_usd"] = round(sum(float(r.get("estimated_usd", 0.0)) for r in reservations.values()), 6)
            self._write(data)
            return BudgetReservation(ok=True, reservation_id=rid, reason="ok", reserved_usd=est)

    def settle(
        self,
        category: str,
        *,
        actual_usd: float | None,
        cost_known: bool = True,
        reservation_id: str | None = None,
        actor: str = "",
        model: str = "",
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        note: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            data = self._read()
            reservations = data.setdefault("reservations", {})
            if reservation_id and reservation_id in reservations:
                reservations.pop(reservation_id, None)
            data["reserved_usd"] = round(sum(float(r.get("estimated_usd", 0.0)) for r in reservations.values()), 6)

            known = bool(cost_known and actual_usd is not None)
            amt = round(max(0.0, float(actual_usd)), 6) if known else None
            if known and amt is not None:
                data["settled_usd"] = round(float(data.get("settled_usd", 0.0)) + amt, 6)
                by_cat = data.setdefault("by_category", {})
                by_cat[category] = round(float(by_cat.get(category, 0.0)) + amt, 6)
            else:
                data["unknown_pricing_calls"] = int(data.get("unknown_pricing_calls", 0)) + 1

            data.setdefault("entries", []).append({
                "ts": round(time.time(), 3),
                "category": category,
                "actor": actor,
                "model": model,
                "actual_usd": amt,
                "cost_known": known,
                "input_tokens": int(input_tokens),
                "cached_tokens": int(cached_tokens),
                "output_tokens": int(output_tokens),
                "note": note,
            })
            self._write(data)
            return self._summary_from_data(data)

    def release(self, reservation_id: str) -> None:
        with self._lock:
            data = self._read()
            reservations = data.setdefault("reservations", {})
            if reservation_id in reservations:
                reservations.pop(reservation_id, None)
                data["reserved_usd"] = round(sum(float(r.get("estimated_usd", 0.0)) for r in reservations.values()), 6)
                self._write(data)

    def _summary_from_data(self, data: dict[str, Any]) -> dict[str, Any]:
        settled = round(float(data.get("settled_usd", 0.0)), 6)
        reserved = round(float(data.get("reserved_usd", 0.0)), 6)
        unknown = int(data.get("unknown_pricing_calls", 0))
        cap = data.get("max_total_cost_usd")
        remaining = round(max(0.0, float(cap) - (settled + reserved)), 6) if cap is not None else None
        return {
            "max_total_cost_usd": cap,
            "limit_mode": "hard" if data.get("hard_limit", True) else "soft",
            "settled_usd": settled,
            "reserved_usd": reserved,
            "committed_usd": round(settled + reserved, 6),
            "remaining_usd": remaining,
            "by_category": dict(data.get("by_category") or {}),
            "unknown_pricing_calls": unknown,
            "cost_known": unknown == 0,
            "entries_count": len(data.get("entries") or []),
        }

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return self._summary_from_data(self._read())

    def entries(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._read().get("entries") or [])

    def is_exhausted(self) -> bool:
        s = self.summary()
        cap = s["max_total_cost_usd"]
        if cap is None:
            return False
        cap_f = float(cap)
        committed = float(s["committed_usd"])
        # Zero budget means free/local models only ($0.00 allowed; any positive spend is exhausted).
        if cap_f == 0.0:
            return committed > 1e-9
        return committed >= cap_f - 1e-9
