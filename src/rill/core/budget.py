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
        from rill.core.fs import write_json_atomic

        write_json_atomic(self.path, data, indent=2)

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
            if reservation_id:
                if reservations.pop(reservation_id, None) is None:
                    return self._summary_from_data(data)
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

# ---------------------------------------------------------------------------
# Global (cross-task, cross-process) budget ledger
# ---------------------------------------------------------------------------

from datetime import datetime, timedelta  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from rill.core.events import _cross_process_file_lock  # noqa: E402
from rill.core.fs import read_json_retry, write_json_atomic  # noqa: E402

GLOBAL_BUDGET_DEFAULTS: dict[str, Any] = {
    "daily_limit_usd": None,
    "monthly_limit_usd": None,
    "timezone": "UTC",
    "unknown_pricing_policy": "block",
}
_MAX_GLOBAL_ENTRIES = 5000


def _nonneg_limit(value: Any, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) < 0:
        raise ValueError(f"{name} must be a non-negative amount or null")
    return float(value)


def _tz(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(str(name or "UTC"))
    except Exception as exc:  # pragma: no cover - validated at the config layer
        raise ValueError(f"Unknown timezone {name!r}") from exc


class GlobalBudgetLedger:
    """Cross-process daily/monthly spending ledger shared by every task and worker.

    All mutations run under an OS file lock so concurrent processes never double-reserve
    or double-settle. Periods are keyed by calendar day / month in the configured IANA
    timezone; resets happen at local midnight and on the 1st of each month.
    """

    _thread_locks_guard = threading.Lock()
    _thread_locks: dict[str, threading.RLock] = {}

    def __init__(
        self,
        path: Path,
        *,
        home: Path | None = None,
        settings: dict[str, Any] | None = None,
        task_id: str = "",
        clock: Any = None,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self.home = Path(home) if home is not None else None
        self._fixed_settings = dict(settings) if settings is not None else None
        self.task_id = str(task_id or "")
        self._clock = clock or time.time
        key = str(self.path.resolve())
        with self._thread_locks_guard:
            self._lock = self._thread_locks.setdefault(key, threading.RLock())

    @classmethod
    def from_home(cls, home: Path, *, task_id: str = "", clock: Any = None) -> "GlobalBudgetLedger":
        base = Path(home)
        return cls(base / "budget" / "global_ledger.json", home=base, task_id=task_id, clock=clock)

    # ---- settings / period helpers ---------------------------------------
    def _settings(self) -> dict[str, Any]:
        out = dict(GLOBAL_BUDGET_DEFAULTS)
        if self._fixed_settings is not None:
            out.update({k: v for k, v in self._fixed_settings.items() if k in GLOBAL_BUDGET_DEFAULTS})
        elif self.home is not None:
            config_path = self.home / "worker.json"
            raw = read_json_retry(config_path, default=None)
            if config_path.exists() and (not isinstance(raw, dict) or not isinstance(raw.get("budget", {}), dict)):
                raise ValueError(f"Cannot read budget configuration: {config_path}")
            if isinstance(raw, dict) and isinstance(raw.get("budget"), dict):
                for k in GLOBAL_BUDGET_DEFAULTS:
                    if k in raw["budget"]:
                        out[k] = raw["budget"][k]
        limits = {
            "daily_limit_usd": _nonneg_limit(out.get("daily_limit_usd"), "daily_limit_usd"),
            "monthly_limit_usd": _nonneg_limit(out.get("monthly_limit_usd"), "monthly_limit_usd"),
        }
        if out.get("unknown_pricing_policy") not in ("block", "allow"):
            out["unknown_pricing_policy"] = "block"
        return {**out, **limits}

    def _period_keys(self, now: float, tz: ZoneInfo) -> dict[str, Any]:
        local = datetime.fromtimestamp(float(now), tz)
        day_key = local.strftime("%Y-%m-%d")
        month_key = local.strftime("%Y-%m")
        nd = local.date() + timedelta(days=1)
        next_day = datetime(nd.year, nd.month, nd.day, tzinfo=tz)
        if local.month == 12:
            next_month = datetime(local.year + 1, 1, 1, tzinfo=tz)
        else:
            next_month = datetime(local.year, local.month + 1, 1, tzinfo=tz)
        return {
            "day": day_key,
            "month": month_key,
            "day_resets_at": next_day.timestamp(),
            "month_resets_at": next_month.timestamp(),
        }

    def _now(self, now: float | None = None) -> float:
        return float(now) if now is not None else float(self._clock())

    # ---- raw state ---------------------------------------------------------
    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "periods": {}, "reservations": {}, "entries": []}
        raw = read_json_retry(self.path, default=None)
        if (not isinstance(raw, dict) or raw.get("version") != 1
                or not isinstance(raw.get("periods"), dict)
                or not isinstance(raw.get("reservations"), dict)
                or not isinstance(raw.get("entries"), list)
                or any(not isinstance(p, dict) or "settled_usd" not in p for p in raw["periods"].values())
                or any(not isinstance(r, dict) or "estimated_usd" not in r for r in raw["reservations"].values())):
            raise ValueError(f"Cannot read global budget ledger. Restore it before continuing: {self.path}")
        return raw

    def _write(self, data: dict[str, Any]) -> None:
        entries = data.get("entries") or []
        if len(entries) > _MAX_GLOBAL_ENTRIES:
            data["entries"] = entries[-_MAX_GLOBAL_ENTRIES:]
        periods = data.get("periods") or {}
        if len(periods) > 300:
            for key in sorted(periods)[: len(periods) - 300]:
                if key.startswith("day:"):
                    periods.pop(key, None)
        write_json_atomic(self.path, data, indent=2)

    @staticmethod
    def _period(data: dict[str, Any], key: str) -> dict[str, Any]:
        periods = data.setdefault("periods", {})
        p = periods.get(key)
        if not isinstance(p, dict):
            p = {"settled_usd": 0.0, "unknown_pricing_calls": 0, "entries_count": 0}
            periods[key] = p
        return p

    def _reserved_by_period(self, data: dict[str, Any], period: str, key: str) -> float:
        total = 0.0
        for r in (data.get("reservations") or {}).values():
            if isinstance(r, dict) and r.get(period) == key:
                total += float(r.get("estimated_usd") or 0.0)
        return round(total, 6)

    def _exhausted_reason(self, data: dict[str, Any], keys: dict[str, Any], settings: dict[str, Any]) -> str | None:
        for label, limit_key, period, key in (
            ("daily_limit", "daily_limit_usd", "day", keys["day"]),
            ("monthly_limit", "monthly_limit_usd", "month", keys["month"]),
        ):
            limit = settings.get(limit_key)
            if limit is None:
                continue
            p = self._period(data, self._period_name(period, key))
            committed = float(p.get("settled_usd") or 0.0) + self._reserved_by_period(data, period, key)
            if limit == 0.0:
                if committed > 1e-9:
                    return label
            elif committed > float(limit) + 1e-9:
                return label
        return None

    @staticmethod
    def _period_name(period: str, key: str) -> str:
        return f"{period}:{key}"

    # ---- operations --------------------------------------------------------
    def reserve(
        self,
        category: str,
        *,
        estimated_usd: float = 0.0,
        cost_known: bool = True,
        actor: str = "",
        note: str = "",
        model: str = "",
        task_id: str | None = None,
        now: float | None = None,
    ) -> BudgetReservation:
        est = max(0.0, float(estimated_usd))
        ts = self._now(now)
        settings = self._settings()
        limits_active = settings["daily_limit_usd"] is not None or settings["monthly_limit_usd"] is not None
        if not cost_known and limits_active and settings["unknown_pricing_policy"] == "block":
            return BudgetReservation(
                ok=False, reservation_id=None, reserved_usd=0.0,
                reason="unknown_pricing: 模型价格未知，无法在已配置全局预算时安全预留（可在预算设置中允许并如实记账）。",
            )
        tz = _tz(settings["timezone"])
        keys = self._period_keys(ts, tz)
        with self._lock, _cross_process_file_lock(self.lock_path):
            data = self._read()
            day_p = self._period(data, self._period_name("day", keys["day"]))
            month_p = self._period(data, self._period_name("month", keys["month"]))
            day_committed = float(day_p.get("settled_usd") or 0.0) + self._reserved_by_period(data, "day", keys["day"])
            month_committed = float(month_p.get("settled_usd") or 0.0) + self._reserved_by_period(data, "month", keys["month"])
            for label, limit, committed in (
                ("daily_limit", settings["daily_limit_usd"], day_committed),
                ("monthly_limit", settings["monthly_limit_usd"], month_committed),
            ):
                if limit is None:
                    continue
                over = (committed + est > 1e-9) if float(limit) == 0.0 else (committed + est > float(limit) + 1e-9)
                if over:
                    return BudgetReservation(
                        ok=False, reservation_id=None, reserved_usd=0.0,
                        reason=f"{label} reached: committed=${committed:.6f} + est=${est:.6f} > limit=${float(limit):.6f}",
                    )
            rid = uuid.uuid4().hex[:12]
            reservations = data.setdefault("reservations", {})
            reservations[rid] = {
                "task_id": task_id if task_id is not None else self.task_id,
                "category": category,
                "actor": actor,
                "model": model,
                "estimated_usd": round(est, 6),
                "cost_known": bool(cost_known),
                "note": note,
                "created_at": round(ts, 3),
                "day": keys["day"],
                "month": keys["month"],
            }
            self._write(data)
            return BudgetReservation(ok=True, reservation_id=rid, reason="ok", reserved_usd=round(est, 6))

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
        task_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = self._now(now)
        settings = self._settings()
        tz = _tz(settings["timezone"])
        keys = self._period_keys(ts, tz)
        with self._lock, _cross_process_file_lock(self.lock_path):
            data = self._read()
            reservations = data.setdefault("reservations", {})
            # Consume a reservation exactly once under the writer lock. Unreserved
            # costs (e.g. a delayed Docker report) use the explicit no-ID path.
            res = reservations.pop(reservation_id, None) if reservation_id else None
            if reservation_id and res is None:
                return self._summary_from_data(data, ts, settings, keys)
            day_key = str(res.get("day")) if isinstance(res, dict) and res.get("day") else keys["day"]
            month_key = str(res.get("month")) if isinstance(res, dict) and res.get("month") else keys["month"]
            day_p = self._period(data, self._period_name("day", day_key))
            month_p = self._period(data, self._period_name("month", month_key))
            known = bool(cost_known and actual_usd is not None)
            amt = round(max(0.0, float(actual_usd)), 6) if known else None
            for p in (day_p, month_p):
                p["entries_count"] = int(p.get("entries_count") or 0) + 1
                if known and amt is not None:
                    p["settled_usd"] = round(float(p.get("settled_usd") or 0.0) + amt, 6)
                else:
                    p["unknown_pricing_calls"] = int(p.get("unknown_pricing_calls") or 0) + 1
            data.setdefault("entries", []).append({
                "ts": round(ts, 3),
                "day": day_key,
                "month": month_key,
                "task_id": task_id if task_id is not None else self.task_id,
                "category": category,
                "actor": actor,
                "model": model,
                "reservation_id": reservation_id,
                "estimated_usd": float(res.get("estimated_usd") or 0.0) if isinstance(res, dict) else None,
                "actual_usd": amt,
                "cost_known": known,
                "input_tokens": int(input_tokens),
                "cached_tokens": int(cached_tokens),
                "output_tokens": int(output_tokens),
                "note": note,
            })
            self._write(data)
            return self._summary_from_data(data, ts, settings, keys)

    def release(self, reservation_id: str | None) -> None:
        if not reservation_id:
            return
        with self._lock, _cross_process_file_lock(self.lock_path):
            data = self._read()
            reservations = data.setdefault("reservations", {})
            if reservation_id in reservations:
                reservations.pop(reservation_id, None)
                self._write(data)

    def _summary_from_data(
        self, data: dict[str, Any], ts: float, settings: dict[str, Any], keys: dict[str, Any],
    ) -> dict[str, Any]:
        def _stats(period: str, key: str, limit: float | None) -> dict[str, Any]:
            p = self._period(data, self._period_name(period, key))
            settled = round(float(p.get("settled_usd") or 0.0), 6)
            reserved = self._reserved_by_period(data, period, key)
            committed = round(settled + reserved, 6)
            unknown = int(p.get("unknown_pricing_calls") or 0)
            remaining = None if limit is None else round(max(0.0, float(limit) - committed), 6)
            if limit is None:
                exhausted = False
            elif float(limit) == 0.0:
                exhausted = committed > 1e-9
            else:
                exhausted = committed > float(limit) + 1e-9
            return {
                "key": key,
                "settled_usd": settled,
                "reserved_usd": reserved,
                "committed_usd": committed,
                "limit_usd": limit,
                "remaining_usd": remaining,
                "unknown_pricing_calls": unknown,
                "entries_count": int(p.get("entries_count") or 0),
                "cost_known": unknown == 0,
                "exhausted": exhausted,
            }

        day = _stats("day", keys["day"], settings["daily_limit_usd"])
        month = _stats("month", keys["month"], settings["monthly_limit_usd"])
        reason = self._exhausted_reason(data, keys, settings)
        return {
            "timezone": settings["timezone"],
            "now": round(ts, 3),
            "day_key": keys["day"],
            "month_key": keys["month"],
            "day_resets_at": keys["day_resets_at"],
            "month_resets_at": keys["month_resets_at"],
            "daily_limit_usd": settings["daily_limit_usd"],
            "monthly_limit_usd": settings["monthly_limit_usd"],
            "unknown_pricing_policy": settings["unknown_pricing_policy"],
            "day": day,
            "month": month,
            "today_spent_usd": day["settled_usd"],
            "month_spent_usd": month["settled_usd"],
            "today_remaining_usd": day["remaining_usd"],
            "month_remaining_usd": month["remaining_usd"],
            "unknown_pricing_calls_today": day["unknown_pricing_calls"],
            "reservations_count": len(data.get("reservations") or {}),
            "entries_count": len(data.get("entries") or []),
            "exhausted": reason is not None,
            "exhausted_reason": reason,
        }

    def summary(self, now: float | None = None) -> dict[str, Any]:
        ts = self._now(now)
        settings = self._settings()
        keys = self._period_keys(ts, _tz(settings["timezone"]))
        with self._lock, _cross_process_file_lock(self.lock_path):
            data = self._read()
            return self._summary_from_data(data, ts, settings, keys)

    def is_exhausted(self, now: float | None = None) -> bool:
        return bool(self.summary(now)["exhausted"])

    def entries(self, *, limit: int = 200, day: str | None = None) -> list[dict[str, Any]]:
        with self._lock, _cross_process_file_lock(self.lock_path):
            data = self._read()
        rows = [e for e in (data.get("entries") or []) if isinstance(e, dict)]
        if day:
            rows = [e for e in rows if e.get("day") == day]
        return rows[-max(1, int(limit)):]


class CompositeBudgetLedger:
    """Per-task BudgetLedger + shared GlobalBudgetLedger behind the Agent ledger interface."""

    def __init__(
        self,
        local: BudgetLedger,
        global_ledger: GlobalBudgetLedger | None,
        *,
        task_id: str = "",
    ) -> None:
        self.local = local
        self.global_ledger = global_ledger
        self.task_id = task_id

    @staticmethod
    def _split(reservation_id: str | None) -> tuple[str | None, str | None]:
        if reservation_id and "|" in reservation_id:
            gid, lid = reservation_id.split("|", 1)
            return (gid or None), (lid or None)
        return None, reservation_id

    def reserve(
        self, category: str, *, estimated_usd: float = 0.0, cost_known: bool = True,
        actor: str = "", note: str = "", model: str = "",
    ) -> BudgetReservation:
        est = max(0.0, float(estimated_usd))
        local_res = self.local.reserve(category, estimated_usd=est if cost_known else 0.0,
                                       actor=actor, note=note)
        if not local_res.ok:
            return local_res
        if self.global_ledger is None:
            return local_res
        try:
            gres = self.global_ledger.reserve(
                category, estimated_usd=est if cost_known else 0.0, cost_known=cost_known,
                actor=actor, note=note, model=model, task_id=self.task_id,
            )
        except Exception:
            if local_res.reservation_id:
                self.local.release(local_res.reservation_id)
            raise
        if not gres.ok:
            if local_res.reservation_id:
                self.local.release(local_res.reservation_id)
            return BudgetReservation(
                ok=False, reservation_id=None, reserved_usd=0.0,
                reason=f"global_budget: {gres.reason}",
            )
        return BudgetReservation(
            ok=True, reservation_id=f"{gres.reservation_id}|{local_res.reservation_id}",
            reason="ok", reserved_usd=local_res.reserved_usd,
        )

    def settle(
        self, category: str, *, actual_usd: float | None, cost_known: bool = True,
        reservation_id: str | None = None, actor: str = "", model: str = "",
        input_tokens: int = 0, cached_tokens: int = 0, output_tokens: int = 0, note: str = "",
    ) -> dict[str, Any]:
        gid, lid = self._split(reservation_id)
        self.local.settle(
            category, actual_usd=actual_usd, cost_known=cost_known, reservation_id=lid,
            actor=actor, model=model, input_tokens=input_tokens, cached_tokens=cached_tokens,
            output_tokens=output_tokens, note=note,
        )
        if self.global_ledger is not None:
            self.global_ledger.settle(
                category, actual_usd=actual_usd, cost_known=cost_known, reservation_id=gid,
                actor=actor, model=model, input_tokens=input_tokens, cached_tokens=cached_tokens,
                output_tokens=output_tokens, note=note, task_id=self.task_id,
            )
        return self.summary()

    def release(self, reservation_id: str | None) -> None:
        gid, lid = self._split(reservation_id)
        if lid:
            self.local.release(lid)
        if gid and self.global_ledger is not None:
            self.global_ledger.release(gid)

    def is_exhausted(self) -> bool:
        if self.local.is_exhausted():
            return True
        return bool(self.global_ledger is not None and self.global_ledger.is_exhausted())

    def summary(self) -> dict[str, Any]:
        local = self.local.summary()
        if self.global_ledger is None:
            return local
        g = self.global_ledger.summary()
        merged = dict(local)
        merged["global"] = g
        merged["cost_known"] = bool(local.get("cost_known", True) and g["day"]["cost_known"] and g["month"]["cost_known"])
        candidates = [v for v in (local.get("remaining_usd"), g["day"]["remaining_usd"], g["month"]["remaining_usd"])
                      if v is not None]
        merged["remaining_usd"] = min(candidates) if candidates else None
        merged["exhausted"] = bool(local.get("remaining_usd") == 0.0 and local.get("max_total_cost_usd") is not None
                                   or g.get("exhausted"))
        merged["global_exhausted"] = bool(g.get("exhausted"))
        merged["exhausted_reason"] = g.get("exhausted_reason") if g.get("exhausted") else None
        return merged
