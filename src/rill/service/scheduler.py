"""Scheduled automation tasks: schedule store, cron/DST-aware next-occurrence, and firing.

Defaults (documented in README):
- one schedule never overlaps itself: while a previous instance is unfinished a due
  slot is recorded as ``skipped_overlap`` and not created;
- occurrences missed while the machine was off are skipped (``misfire_policy=skip``)
  and recorded as ``missed``; ``run_once`` fires only the latest missed occurrence;
- every firing creates an independent task instance whose ``summary`` links back to
  the schedule (``schedule_id``, ``schedule_run_id``, ``scheduled_for``);
- editing a schedule never mutates already-created instances.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rill.config.settings import get_rill_home
from rill.core.events import _cross_process_file_lock
from rill.core.fs import read_json_retry, write_json_atomic
from rill.service.worker_config import load_worker_config

SCHEDULE_KINDS = ("once", "interval", "daily", "weekly", "cron")
MISFIRE_POLICIES = ("skip", "run_once")
UNFINISHED_RUN_STATUSES = frozenset({"pending", "running", "settling", "waiting_approval", "paused", "blocked"})
_MAX_RUNS = 200
_SCHEDULE_ID_RE = re.compile(r"^sch-[a-z0-9]{6,20}$")

_TASK_OPTION_DEFAULTS: dict[str, Any] = {
    "profile": "neutral",
    "mode": "audit",
    "provider": None,
    "model": None,
    "effort": None,
    "sandbox": "local",
    "docker_image": None,
    "airgap": False,
    "egress_allow": [],
    "extra_mounts": [],
    "max_waves": 24,
    "max_wall_s": None,
    "wave_max_wall_s": 3600,
    "wave_max_turns": None,
    "stall_timeout_s": 600,
    "stuck_hard_stop": 4,
    "acceptance": "human_review",
    "deliverable": None,
    "delivery_checks": None,
    "enable_goal_tool": None,
    "enable_team_tool": None,
    "settlement_enabled": None,
    "settlement_max_turns": 4,
    "max_turns": None,
}


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def get_tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(
            f"未知时区 {name!r}，请使用 IANA 名称（例如 Asia/Shanghai 或 UTC）；Windows 需安装 tzdata。"
        ) from exc


def resolve_local_epoch(y: int, m: int, d: int, hh: int, mm: int, tz: ZoneInfo) -> float:
    """Epoch for a local wall time; nonexistent DST times shift forward, ambiguous uses fold=0."""
    naive = datetime(y, m, d, hh, mm)
    for shift in range(0, 181):
        cand = naive + timedelta(minutes=shift)
        aware = cand.replace(tzinfo=tz)
        roundtrip = aware.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None)
        if roundtrip == cand:
            return aware.timestamp()
    raise ValueError(f"无法解析本地时间 {naive} ({tz})")


def parse_hhmm(value: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value or ""))
    if not m:
        raise ValueError(f"时间格式应为 HH:MM，得到 {value!r}")
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh > 23 or mm > 59:
        raise ValueError(f"无效时间 {value!r}")
    return hh, mm


def parse_duration(value: str | int | float) -> int:
    """Parse '30s', '5m', '2h', '1d' or a number of seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = int(value)
    else:
        text = str(value).strip().lower()
        m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", text)
        if not m:
            raise ValueError(f"无效间隔时长 {value!r}（示例：30s、5m、2h）")
        mult = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
        seconds = int(float(m.group(1)) * mult)
    if seconds < 1:
        raise ValueError("间隔时长必须至少为 1 秒。")
    return seconds


def parse_at(value: str | int | float, tz: ZoneInfo) -> float:
    """Parse an ISO-8601 timestamp (naive = schedule timezone) or epoch seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(f"无法解析时间 {value!r}，请使用 ISO-8601（如 2026-12-20T09:00:00+08:00）或 Unix 时间戳。") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.timestamp()


# ---------------------------------------------------------------------------
# Cron
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _CronField:
    values: frozenset[int]
    wildcard: bool


def _parse_cron_field(raw: str, lo: int, hi: int, name: str) -> _CronField:
    text = raw.strip()
    if not text:
        raise ValueError(f"Cron {name} 字段不能为空。")
    values: set[int] = set()
    wildcard = text == "*"
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Cron {name} 字段格式无效：{raw!r}")
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            if not re.fullmatch(r"\d+", step_s) or int(step_s) < 1:
                raise ValueError(f"Cron 步长无效：{part!r}")
            step = int(step_s)
        else:
            base = part
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            if not re.fullmatch(r"\d+", a) or not re.fullmatch(r"\d+", b):
                raise ValueError(f"Cron 范围无效：{part!r}")
            start, end = int(a), int(b)
        else:
            if not re.fullmatch(r"\d+", base):
                raise ValueError(f"Cron 数值无效：{part!r}")
            start = int(base)
            end = hi if step > 1 and "/" in part else start
        if name == "day-of-week":
            if start == 7 and end in (7, 0):
                start = end = 0
            elif end == 7:
                end = 6  # 0-7 range covers Sunday at both ends; map to 0..6 (7 handled above)
        if start < lo or end > hi or start > end:
            raise ValueError(f"Cron {name} 超出范围 [{lo}, {hi}]：{part!r}")
        values.update(range(start, end + 1, step))
    if name == "day-of-week" and 7 in values:
        values.discard(7)
        values.add(0)
    if not values:
        raise ValueError(f"Cron {name} 字段没有匹配值：{raw!r}")
    return _CronField(frozenset(values), wildcard)


def parse_cron(expr: str) -> tuple[_CronField, _CronField, _CronField, _CronField, _CronField]:
    parts = str(expr or "").split()
    if len(parts) != 5:
        raise ValueError("Cron 表达式必须是 5 个字段：分 时 日 月 周（例如 '*/15 9-18 * * 1-5'）。")
    minute = _parse_cron_field(parts[0], 0, 59, "minute")
    hour = _parse_cron_field(parts[1], 0, 23, "hour")
    dom = _parse_cron_field(parts[2], 1, 31, "day-of-month")
    month = _parse_cron_field(parts[3], 1, 12, "month")
    dow = _parse_cron_field(parts[4], 0, 6, "day-of-week")
    return minute, hour, dom, month, dow


def _cron_day_matches(d: date, dom: _CronField, dow: _CronField) -> bool:
    dom_ok = d.day in dom.values
    dow_ok = ((d.isoweekday() % 7) in dow.values)  # cron: 0 = Sunday
    if dom.wildcard and dow.wildcard:
        return True
    if dom.wildcard:
        return dow_ok
    if dow.wildcard:
        return dom_ok
    return dom_ok or dow_ok


def cron_next(expr: str, after: float, tz: ZoneInfo) -> float:
    """Next cron occurrence strictly after ``after`` (epoch seconds)."""
    minute, hour, dom, month, dow = parse_cron(expr)
    local = datetime.fromtimestamp(after, tz)
    start_date = local.date()
    hours = sorted(hour.values)
    minutes = sorted(minute.values)
    for day_offset in range(0, 366 * 5):
        d = start_date + timedelta(days=day_offset)
        if d.month not in month.values:
            continue
        if not _cron_day_matches(d, dom, dow):
            continue
        for hh in hours:
            for mm in minutes:
                ts = resolve_local_epoch(d.year, d.month, d.day, hh, mm, tz)
                if ts > after + 1e-6:
                    return ts
    raise ValueError(f"Cron 表达式在 5 年内没有下一次执行时间：{expr!r}")


# ---------------------------------------------------------------------------
# Next occurrence for all schedule kinds
# ---------------------------------------------------------------------------

def _weekday_index(name: str) -> int:
    names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    low = str(name).strip().lower()[:3]
    if low in names:
        return names.index(low)
    if re.fullmatch(r"\d", str(name).strip()):
        v = int(str(name).strip())
        if 0 <= v <= 6:
            return v
    raise ValueError(f"无效星期 {name!r}（使用 0-6，0 表示周一，或 mon..sun）")


def normalize_weekdays(values: Any) -> list[int]:
    if isinstance(values, str):
        items: list[Any] = [v for v in re.split(r"[,\s]+", values.strip()) if v]
    elif isinstance(values, (list, tuple)):
        items = list(values)
    else:
        raise ValueError("weekdays 必须是列表或逗号分隔字符串。")
    out = sorted({_weekday_index(v) for v in items})
    if not out:
        raise ValueError("weekly 计划至少需要一个 weekday。")
    return out


def next_occurrence(sched: dict[str, Any], after: float) -> float | None:
    """First occurrence strictly after ``after`` for a normalized schedule dict."""
    kind = sched["kind"]
    tz = get_tz(sched["timezone"])
    if kind == "once":
        at = float(sched["at"])
        return at if at > after + 1e-6 else None
    if kind == "interval":
        every = int(sched["every_s"])
        anchor = float(sched.get("anchor_at") or sched.get("created_at") or after)
        if after < anchor:
            return anchor
        k = math.floor((after - anchor) / every) + 1
        return anchor + k * every
    if kind in ("daily", "weekly"):
        hh, mm = parse_hhmm(sched["time"])
        weekdays = set(sched.get("weekdays") or [])
        local_after = datetime.fromtimestamp(after, tz)
        d = local_after.date()
        for _ in range(0, 400):
            if kind == "daily" or (d.isoweekday() - 1) in weekdays:
                ts = resolve_local_epoch(d.year, d.month, d.day, hh, mm, tz)
                if ts > after + 1e-6:
                    return ts
            d = d + timedelta(days=1)
        return None
    if kind == "cron":
        return cron_next(sched["cron"], after, tz)
    raise ValueError(f"未知调度类型 {kind!r}")


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------

def _validate_bool(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} 必须是 true/false。")
    return value


def _validate_int(name: str, value: Any, *, minimum: int = 0, allow_none: bool = False) -> int | None:
    if value is None and allow_none:
        return None
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} 必须是 >= {minimum} 的整数。")
    return value


def _validate_money(name: str, value: Any, *, allow_none: bool = False) -> float | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or float(value) < 0:
        raise ValueError(f"{name} 必须是非负金额。")
    return float(value)


def _validate_checks(checks: Any) -> list[dict[str, Any]] | None:
    if checks is None:
        return None
    if not isinstance(checks, list) or not checks:
        raise ValueError("delivery_checks 至少包含一项验收条件。")
    from rill.service.manager import _delivery_criteria
    from rill.service.manager import TaskRequest
    # Reuse the service validation on a placeholder workspace (paths are checked at task creation).
    fields = set()
    for check in checks:
        if not isinstance(check, dict):
            raise ValueError("delivery_checks 每项必须是对象。")
        fields.update(check.keys())
        if check.get("kind") not in ("file_nonempty", "json_valid", "json_schema", "junit_passed", "human_review"):
            kind = check.get("kind")
            if kind is not None:
                raise ValueError(f"未知验收类型 {kind!r}")
    return [dict(c) for c in checks]


def normalize_schedule(data: dict[str, Any], *, schedule_id: str | None = None, home: Path | None = None,
                       now: float | None = None, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate and normalise a schedule definition."""
    if not isinstance(data, dict):
        raise ValueError("计划必须是 JSON 对象。")
    ts = float(now) if now is not None else time.time()
    allowed = {
        "schedule_id", "title", "task", "workdir", "kind", "at", "every_s", "anchor_at", "time", "weekdays",
        "cron", "timezone", "enabled", "misfire_policy", "overlap_policy", "per_run_cost_usd",
        "total_budget_usd", "created_at", "updated_at", "last_checked_at", "last_run_at", "last_task_id",
        "fired",
    } | set(_TASK_OPTION_DEFAULTS)
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"未知计划字段: {sorted(unknown)}")
    base = dict(existing or {})
    merged = {**base, **data}
    task = str(merged.get("task") or "").strip()
    if not task:
        raise ValueError("定时任务需要非空的 task 目标描述。")
    workdir_raw = str(merged.get("workdir") or "").strip()
    if not workdir_raw:
        raise ValueError("定时任务需要 workdir。")
    workdir = str(Path(workdir_raw).expanduser().resolve())
    kind = str(merged.get("kind") or "").strip()
    if not kind:
        inferred: list[str] = []
        if merged.get("at") is not None:
            inferred.append("once")
        if merged.get("every_s") is not None:
            inferred.append("interval")
        if merged.get("cron"):
            inferred.append("cron")
        if merged.get("time") is not None:
            inferred.append("weekly" if merged.get("weekdays") is not None else "daily")
        if len(inferred) == 1:
            kind = inferred[0]
    if kind not in SCHEDULE_KINDS:
        raise ValueError(f"未知调度类型 {kind!r}，可选：{', '.join(SCHEDULE_KINDS)}")
    tz_name = str(merged.get("timezone") or "").strip()
    if not tz_name:
        tz_name = load_worker_config(home, strict=False)["budget"]["timezone"] if home is not None else "UTC"
    get_tz(tz_name)

    out: dict[str, Any] = {
        "schedule_id": schedule_id or str(merged.get("schedule_id") or f"sch-{uuid.uuid4().hex[:10]}"),
        "title": str(merged.get("title") or task[:48]),
        "task": task,
        "workdir": workdir,
        "kind": kind,
        "timezone": tz_name,
        "enabled": _validate_bool("enabled", bool(merged.get("enabled", True))),
        "misfire_policy": str(merged.get("misfire_policy") or "skip"),
        "overlap_policy": str(merged.get("overlap_policy") or "skip"),
        "per_run_cost_usd": _validate_money("per_run_cost_usd", merged.get("per_run_cost_usd")),
        "total_budget_usd": _validate_money("total_budget_usd", merged.get("total_budget_usd"), allow_none=True),
        "created_at": float(base.get("created_at") or merged.get("created_at") or ts),
        "updated_at": ts,
        "last_checked_at": merged.get("last_checked_at"),
        "last_run_at": merged.get("last_run_at"),
        "last_task_id": merged.get("last_task_id"),
        "fired": sorted({int(x) for x in (merged.get("fired") or [])})[-200:],
    }
    if out["per_run_cost_usd"] is None:
        raise ValueError("定时任务需要 per_run_cost_usd（单次运行预算，0 表示仅免费模型）。")
    if out["misfire_policy"] not in MISFIRE_POLICIES:
        raise ValueError(f"misfire_policy 必须是 {MISFIRE_POLICIES} 之一。")
    if out["overlap_policy"] != "skip":
        raise ValueError("当前仅支持 overlap_policy=skip（同一定时任务禁止重叠运行）。")
    for key, default in _TASK_OPTION_DEFAULTS.items():
        out[key] = merged.get(key, default)

    if kind == "once":
        if merged.get("at") is None:
            raise ValueError("once 计划需要 at 时间。")
        out["at"] = parse_at(merged["at"], get_tz(tz_name))
    elif kind == "interval":
        every = merged.get("every_s")
        if every is None:
            raise ValueError("interval 计划需要 every_s。")
        out["every_s"] = parse_duration(every)
        anchor = merged.get("anchor_at")
        out["anchor_at"] = float(anchor) if anchor is not None else out["created_at"]
    elif kind in ("daily", "weekly"):
        if merged.get("time") is None:
            raise ValueError(f"{kind} 计划需要 time（HH:MM）。")
        hh, mm = parse_hhmm(merged["time"])
        out["time"] = f"{hh:02d}:{mm:02d}"
        if kind == "weekly":
            if merged.get("weekdays") is None:
                raise ValueError("weekly 计划需要 weekdays。")
            out["weekdays"] = normalize_weekdays(merged["weekdays"])
    elif kind == "cron":
        expr = str(merged.get("cron") or "").strip()
        parse_cron(expr)
        out["cron"] = " ".join(expr.split())

    out["profile"] = str(out["profile"] or "neutral")
    if out["profile"] not in ("neutral", "objective", "security"):
        raise ValueError("profile 必须是 neutral / objective / security。")
    out["max_waves"] = _validate_int("max_waves", out["max_waves"], minimum=1)
    out["wave_max_wall_s"] = _validate_int("wave_max_wall_s", out["wave_max_wall_s"], minimum=30)
    out["stall_timeout_s"] = _validate_int("stall_timeout_s", out["stall_timeout_s"], minimum=10)
    out["stuck_hard_stop"] = _validate_int("stuck_hard_stop", out["stuck_hard_stop"], minimum=1)
    out["settlement_max_turns"] = _validate_int("settlement_max_turns", out["settlement_max_turns"], minimum=0)
    for key in ("max_wall_s", "wave_max_turns", "max_turns"):
        out[key] = _validate_int(key, out[key], minimum=1, allow_none=True)
    out["airgap"] = _validate_bool("airgap", bool(out["airgap"]))
    out["egress_allow"] = [str(x) for x in (out.get("egress_allow") or [])]
    out["extra_mounts"] = [str(x) for x in (out.get("extra_mounts") or [])]
    if out["acceptance"] not in ("file_nonempty", "json_valid", "human_review"):
        raise ValueError("acceptance 必须是 file_nonempty / json_valid / human_review。")
    if out["acceptance"] != "human_review" and not out["deliverable"]:
        raise ValueError("非 human_review 验收需要 deliverable 路径。")
    if out["delivery_checks"] is not None:
        out["delivery_checks"] = _validate_checks(out["delivery_checks"])
    for key in ("enable_goal_tool", "enable_team_tool", "settlement_enabled"):
        if out[key] is not None:
            out[key] = _validate_bool(key, out[key])
    return out


# ---------------------------------------------------------------------------
# Schedule store
# ---------------------------------------------------------------------------

class ScheduleStore:
    """File-backed schedule store under `<RILL_HOME>/schedules/`."""

    _guard = threading.Lock()
    _locks: dict[str, threading.RLock] = {}

    def __init__(self, home: Path | None = None) -> None:
        self.home = Path(home) if home is not None else get_rill_home()
        self.root = self.home / "schedules"
        self.runs_root = self.root / "runs"
        self.lock_path = self.root / ".lock"
        key = str(self.root.resolve())
        with self._guard:
            self._tlock = self._locks.setdefault(key, threading.RLock())

    def _path(self, schedule_id: str) -> Path:
        if not _SCHEDULE_ID_RE.fullmatch(str(schedule_id)):
            raise KeyError(f"Unknown schedule_id: {schedule_id!r}")
        return self.root / f"{schedule_id}.json"

    @contextmanager
    def dispatch_lock(self, schedule_id: str):
        """Serialize check + enqueue + history with other schedulers and manual runs."""
        path = self._path(schedule_id).with_suffix(".dispatch.lock")
        with self._tlock, _cross_process_file_lock(path):
            yield

    def _runs_path(self, schedule_id: str) -> Path:
        return self.runs_root / f"{schedule_id}.json"

    @staticmethod
    def _read_dict(path: Path) -> dict[str, Any] | None:
        data = read_json_retry(path, default=None)
        return data if isinstance(data, dict) else None

    def list_schedules(self) -> list[dict[str, Any]]:
        if not self.root.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for path in sorted(self.root.glob("sch-*.json")):
            data = self._read_dict(path)
            if data and data.get("schedule_id"):
                out.append(data)
        out.sort(key=lambda d: (str(d.get("title") or ""), str(d.get("schedule_id"))))
        return out

    def get(self, schedule_id: str) -> dict[str, Any]:
        path = self._path(schedule_id)
        data = self._read_dict(path)
        if data is None:
            raise KeyError(f"Unknown schedule_id: {schedule_id!r}")
        data.setdefault("schedule_id", schedule_id)
        return data

    def exists(self, schedule_id: str) -> bool:
        try:
            return self._path(schedule_id).is_file()
        except KeyError:
            return False

    def create(self, data: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        sched = normalize_schedule(data, home=self.home, now=now)
        ts = float(now) if now is not None else time.time()
        sched["last_checked_at"] = sched.get("last_checked_at") or ts
        with self._tlock, _cross_process_file_lock(self.lock_path):
            self.root.mkdir(parents=True, exist_ok=True)
            write_json_atomic(self._path(sched["schedule_id"]), sched, indent=2)
        return sched

    def update(self, schedule_id: str, patch: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        ts = float(now) if now is not None else time.time()
        with self.dispatch_lock(schedule_id), _cross_process_file_lock(self.lock_path):
            existing = self.get(schedule_id)
            clean = {k: v for k, v in patch.items()
                     if k not in ("schedule_id", "created_at", "fired", "last_checked_at", "last_run_at", "last_task_id")}
            merged = {**existing, **clean}
            sched = normalize_schedule(merged, schedule_id=schedule_id, home=self.home, now=ts, existing=existing)
            sched["created_at"] = existing.get("created_at", ts)
            sched["last_checked_at"] = ts  # schedule changed: do not back-fill occurrences under the old rule
            sched["last_run_at"] = existing.get("last_run_at")
            sched["last_task_id"] = existing.get("last_task_id")
            sched["fired"] = existing.get("fired") or []
            write_json_atomic(self._path(schedule_id), sched, indent=2)
            return sched

    def set_enabled(self, schedule_id: str, enabled: bool, *, now: float | None = None) -> dict[str, Any]:
        ts = float(now) if now is not None else time.time()
        with self.dispatch_lock(schedule_id), _cross_process_file_lock(self.lock_path):
            sched = self.get(schedule_id)
            sched["enabled"] = bool(enabled)
            sched["updated_at"] = ts
            if enabled:
                sched["last_checked_at"] = ts  # re-enabling does not back-fire missed slots
            write_json_atomic(self._path(schedule_id), sched, indent=2)
            return sched

    def delete(self, schedule_id: str) -> bool:
        with self.dispatch_lock(schedule_id), _cross_process_file_lock(self.lock_path):
            path = self._path(schedule_id)
            existed = path.is_file()
            if existed:
                path.unlink()
            rp = self._runs_path(schedule_id)
            if rp.is_file():
                rp.unlink()
            return existed

    def history(self, schedule_id: str) -> tuple[list[dict[str, Any]], float]:
        path = self._runs_path(schedule_id)
        if not path.exists():
            return [], 0.0
        data = read_json_retry(path, default=None)
        rows = data.get("runs") if isinstance(data, dict) else data
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError(f"Cannot read schedule history: {path}")
        archived = data.get("archived_spent_usd", 0.0) if isinstance(data, dict) else 0.0
        return rows, float(archived)

    def load_runs(self, schedule_id: str) -> list[dict[str, Any]]:
        return self.history(schedule_id)[0]

    def save_runs(self, schedule_id: str, runs: list[dict[str, Any]]) -> None:
        # A bounded UI history must not truncate the lifetime budget or a still-open instance.
        _, archived = self.history(schedule_id)
        retained = []
        for run in runs[:-_MAX_RUNS]:
            if run.get("task_id") and run.get("status") in UNFINISHED_RUN_STATUSES:
                retained.append(run)
            else:
                archived += float(run.get("cost_usd") or 0)
        write_json_atomic(self._runs_path(schedule_id), {
            "runs": retained + runs[-_MAX_RUNS:], "archived_spent_usd": round(archived, 6),
        }, indent=2)

    def append_run(self, schedule_id: str, run: dict[str, Any]) -> None:
        with self._tlock, _cross_process_file_lock(self.lock_path):
            runs = self.load_runs(schedule_id)
            runs.append(run)
            self.save_runs(schedule_id, runs)

    def update_run(self, schedule_id: str, run_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        with self._tlock, _cross_process_file_lock(self.lock_path):
            runs = self.load_runs(schedule_id)
            for run in runs:
                if run.get("run_id") == run_id:
                    run.update(patch)
                    self.save_runs(schedule_id, runs)
                    return run
            return None

    def mutate(self, schedule_id: str, fn: Callable[[dict[str, Any]], dict[str, Any] | None],
               *, now: float | None = None) -> dict[str, Any]:
        """Atomic read-modify-write of a schedule JSON under the store lock."""
        ts = float(now) if now is not None else time.time()
        with self._tlock, _cross_process_file_lock(self.lock_path):
            sched = self.get(schedule_id)
            out = fn(dict(sched))
            if out is not None:
                sched = out
            sched["updated_at"] = ts
            write_json_atomic(self._path(schedule_id), sched, indent=2)
            return sched


# ---------------------------------------------------------------------------
# Scheduler: fire due schedules
# ---------------------------------------------------------------------------

class Scheduler:
    """Evaluates schedules and creates independent autonomous task instances."""

    def __init__(self, home: Path | None = None, *, service: Any = None, queue: Any = None,
                 store: ScheduleStore | None = None, now_fn: Callable[[], float] | None = None,
                 defer_launch: bool = False) -> None:
        from rill.service.manager import RillService
        from rill.service.worker import AutomationQueue

        self.home = Path(home) if home is not None else get_rill_home()
        self.service = service or RillService(home=self.home)
        self.queue = queue or AutomationQueue(self.service)
        self.store = store or ScheduleStore(self.home)
        self._now = now_fn or time.time
        self.defer_launch = bool(defer_launch)
        self._tlock = threading.Lock()

    # ---- helpers -----------------------------------------------------------
    def _misfire_grace_s(self) -> float:
        try:
            return float(load_worker_config(self.home, strict=False)["worker"]["misfire_grace_s"])
        except Exception:
            return 300.0

    def _global_budget_exhausted(self) -> tuple[bool, str]:
        try:
            from rill.core.budget import GlobalBudgetLedger

            s = GlobalBudgetLedger.from_home(self.home).summary()
            return bool(s.get("exhausted")), str(s.get("exhausted_reason") or "")
        except (OSError, ValueError) as exc:
            return True, f"无法读取全局预算: {exc}"

    def _refresh_runs(self, sched: dict[str, Any]) -> tuple[list[dict[str, Any]], float, int]:
        """Sync run status/cost from task records; returns (runs, spent_usd, unfinished_count)."""
        changed = False
        runs, spent = self.store.history(sched["schedule_id"])
        unfinished = 0
        for run in runs:
            tid = run.get("task_id")
            status = str(run.get("status") or "")
            if tid and status not in ("missed", "skipped_overlap", "skipped_budget", "failed"):
                rec = self.service.store.get_record(tid)
                if rec is not None:
                    summary = rec.summary or {}
                    new_status = rec.status
                    cost = summary.get("cost_usd")
                    known = bool(summary.get("cost_known", True))
                    updates: dict[str, Any] = {}
                    if new_status and new_status != status:
                        updates["status"] = new_status
                    if isinstance(cost, (int, float)) and cost >= 0:
                        if run.get("cost_usd") != round(float(cost), 6):
                            updates["cost_usd"] = round(float(cost), 6)
                        if run.get("cost_known") != known:
                            updates["cost_known"] = known
                    if updates:
                        run.update(updates)
                        changed = True
                    status = str(run.get("status") or "")
            if isinstance(run.get("cost_usd"), (int, float)):
                spent += float(run["cost_usd"])
            if run.get("task_id") and status in UNFINISHED_RUN_STATUSES:
                unfinished += 1
        if changed:
            self.store.save_runs(sched["schedule_id"], runs)
        return runs, round(spent, 6), unfinished

    def _make_run(self, *, scheduled_for: float, trigger: str, status: str, task_id: str | None = None,
                  reason: str = "", cost_usd: float = 0.0) -> dict[str, Any]:
        now = self._now()
        return {
            "run_id": f"run-{uuid.uuid4().hex[:10]}",
            "task_id": task_id,
            "scheduled_for": round(float(scheduled_for), 3),
            "trigger": trigger,
            "status": status,
            "reason": reason,
            "cost_usd": cost_usd,
            "cost_known": True,
            "created_at": round(now, 3),
            "updated_at": round(now, 3),
            "error": None,
        }

    def _build_request(self, sched: dict[str, Any]):
        from rill.service.manager import TaskRequest

        return TaskRequest(
            task=str(sched["task"]),
            workdir=Path(sched["workdir"]),
            kind="campaign",
            interaction_mode="autonomous",
            title=str(sched.get("title") or ""),
            profile=sched.get("profile") or "neutral",
            mode=sched.get("mode") or "audit",
            provider=sched.get("provider") or None,
            model=sched.get("model") or None,
            effort=sched.get("effort") or None,
            sandbox=sched.get("sandbox") or "local",
            docker_image=sched.get("docker_image") or None,
            airgap=bool(sched.get("airgap")),
            egress_allow=list(sched.get("egress_allow") or []),
            extra_mounts=list(sched.get("extra_mounts") or []),
            max_turns=sched.get("max_turns"),
            max_wall_s=sched.get("max_wall_s"),
            max_total_cost=float(sched["per_run_cost_usd"]),
            max_waves=int(sched.get("max_waves") or 24),
            wave_max_wall_s=int(sched.get("wave_max_wall_s") or 3600),
            wave_max_turns=sched.get("wave_max_turns"),
            stall_timeout_s=int(sched.get("stall_timeout_s") or 600),
            stuck_hard_stop=int(sched.get("stuck_hard_stop") or 4),
            enable_goal_tool=sched.get("enable_goal_tool"),
            enable_team_tool=sched.get("enable_team_tool"),
            settlement_enabled=sched.get("settlement_enabled"),
            settlement_max_turns=int(sched.get("settlement_max_turns") or 4),
            acceptance=str(sched.get("acceptance") or "human_review"),
            deliverable=sched.get("deliverable"),
            delivery_checks=sched.get("delivery_checks"),
        )

    def _execute_fire(self, sched: dict[str, Any], *, scheduled_for: float, trigger: str) -> dict[str, Any]:
        """Create the task instance and record the run (assumes any slot dedupe already happened)."""
        sid = sched["schedule_id"]
        run = self._make_run(scheduled_for=scheduled_for, trigger=trigger, status="creating")
        task_id: str | None = None
        try:
            req = self._build_request(sched)
            res = self.queue.enqueue(req, defer=self.defer_launch)
            task_id = str(res["task_id"])
            run["task_id"] = task_id
            run["status"] = str(res.get("status") or "pending")
            # Link the instance back to its schedule without touching the pinned task request.
            entry = self.service.store.get_entry(task_id)
            if entry and entry.get("state_path"):
                from rill.core.lifecycle import TaskLifecycleStore

                lc = TaskLifecycleStore(Path(entry["state_path"]))
                rec = lc.update_summary({
                    "schedule_id": sid,
                    "schedule_run_id": run["run_id"],
                    "scheduled_for": round(float(scheduled_for), 3),
                    "schedule_trigger": trigger,
                })
                self.service.store.sync_record(rec)
        except Exception as exc:  # noqa: BLE001 - recorded on the run; daemon keeps running
            run["status"] = "failed"
            run["error"] = f"{type(exc).__name__}: {exc}"[:800]
        self.store.append_run(sid, run)

        def _book(s: dict[str, Any]) -> dict[str, Any]:
            s["last_run_at"] = round(self._now(), 3)
            if task_id:
                s["last_task_id"] = task_id
            return s

        try:
            self.store.mutate(sid, _book)
        except KeyError:
            pass
        return run

    # ---- tick --------------------------------------------------------------
    def tick(self, now: float | None = None) -> list[dict[str, Any]]:
        ts = float(now) if now is not None else float(self._now())
        created: list[dict[str, Any]] = []
        with self._tlock:
            for sched in self.store.list_schedules():
                try:
                    sid = sched["schedule_id"]
                    with self.store.dispatch_lock(sid):
                        created.extend(self._tick_one(self.store.get(sid), ts))
                except KeyError:
                    continue
                except Exception as exc:  # noqa: BLE001 - one bad schedule must not stop others
                    from rill.service.daemon import append_worker_log

                    append_worker_log(self.home, f"schedule {sched.get('schedule_id')} tick error: {exc}")
        return created

    @staticmethod
    def _due_slots(sched: dict[str, Any], cursor: float, now: float) -> list[float]:
        """Keep the most recent history window, even after long downtime."""
        if sched["kind"] == "interval":
            step = int(sched["every_s"])
            cursor = max(cursor, now - step * _MAX_RUNS)
        if sched["kind"] == "cron" and now - cursor > _MAX_RUNS * 60:
            # Cron is minute-based. Walk backwards by calendar date to avoid replaying
            # every elapsed minute and to preserve local gap/fold resolution.
            minute, hour, dom, month, dow = parse_cron(sched["cron"])
            tz = get_tz(sched["timezone"])
            day = datetime.fromtimestamp(now, tz).date()
            first = datetime.fromtimestamp(cursor, tz).date()
            recent = []
            while day >= first:
                if day.month in month.values and _cron_day_matches(day, dom, dow):
                    for hh in sorted(hour.values, reverse=True):
                        for mm in sorted(minute.values, reverse=True):
                            ts = resolve_local_epoch(day.year, day.month, day.day, hh, mm, tz)
                            if cursor + 1e-6 < ts <= now + 1e-6 and (not recent or ts < recent[-1]):
                                recent.append(ts)
                                if len(recent) == _MAX_RUNS:
                                    return recent[::-1]
                day -= timedelta(days=1)
            return recent[::-1]
        if sched["kind"] in ("daily", "weekly"):
            cursor = max(cursor, now - (_MAX_RUNS + 1) * 7 * 86400)
        due = []
        while cursor < now:
            nxt = next_occurrence(sched, cursor)
            if nxt is None or nxt <= cursor or nxt > now + 1e-6:
                break
            due.append(nxt)
            cursor = nxt
        return due[-_MAX_RUNS:]

    def _tick_one(self, sched: dict[str, Any], now: float) -> list[dict[str, Any]]:
        sid = sched["schedule_id"]
        if not sched.get("enabled", True):
            return []
        grace = self._misfire_grace_s()
        last_checked = sched.get("last_checked_at")
        cursor = float(last_checked) if isinstance(last_checked, (int, float)) else float(sched.get("created_at") or now)
        fired_int = set(int(x) for x in (sched.get("fired") or []))
        due: list[float] = []
        if sched["kind"] == "once":
            at = float(sched["at"])
            if at <= now + 1e-6 and int(round(at)) not in fired_int:
                due.append(at)
        else:
            cursor = max(cursor, float(sched.get("created_at") or cursor) - 1e-6)
            due = self._due_slots(sched, cursor, now)
        if not due:
            self._update_last_checked(sid, now)
            return []
        # Deduplicate against already-fired slots and decide which slots to act on.
        fresh = [slot for slot in due if int(round(slot)) not in fired_int]
        missed = [slot for slot in fresh if now - slot > grace]
        recent = [slot for slot in fresh if now - slot <= grace]
        policy = str(sched.get("misfire_policy") or "skip")
        to_fire: list[float] = list(recent)
        if fresh and policy == "run_once":
            to_fire = fresh[-1:]
            missed = fresh[:-1]
        out: list[dict[str, Any]] = []
        if missed:
            # dispatch_lock serializes this batch against ticks, manual runs and edits.
            history = self.store.load_runs(sid)
            history.extend(self._make_run(scheduled_for=slot, trigger="scheduled", status="missed",
                                          reason="已跳过较早的执行时间") for slot in missed)
            self.store.save_runs(sid, history)
        for slot in sorted(to_fire):
            if not self._claim_slot(sid, slot):
                continue  # another scheduler already took this slot
            # Re-read schedule state that may have changed concurrently.
            try:
                current = self.store.get(sid)
            except KeyError:
                break
            runs_now, spent_now, unfinished_now = self._refresh_runs(current)
            if unfinished_now > 0:
                self.store.append_run(sid, self._make_run(
                    scheduled_for=slot, trigger="scheduled", status="skipped_overlap",
                    reason="上一次执行尚未完成（overlap_policy=skip）"))
                continue
            exhausted, why = self._global_budget_exhausted()
            per_run = float(current["per_run_cost_usd"])
            total = current.get("total_budget_usd")
            budget_block = False
            if exhausted:
                budget_block = True
                reason = f"全局预算已耗尽（{why}）"
            elif total is not None and spent_now + per_run > float(total) + 1e-9:
                budget_block = True
                reason = f"累计预算不足（已用 ${spent_now:.4f} + 本次 ${per_run:.4f} > 上限 ${float(total):.4f}）"
            if budget_block:
                self.store.append_run(sid, self._make_run(
                    scheduled_for=slot, trigger="scheduled", status="skipped_budget", reason=reason))
                continue
            out.append(self._execute_fire(current, scheduled_for=slot, trigger="scheduled"))
        self._update_last_checked(sid, now)
        return out

    def _update_last_checked(self, sid: str, now: float) -> None:
        def _apply(s: dict[str, Any]) -> dict[str, Any]:
            prev = s.get("last_checked_at")
            if not isinstance(prev, (int, float)) or now > float(prev):
                s["last_checked_at"] = now
            return s

        try:
            self.store.mutate(sid, _apply, now=now)
        except KeyError:
            pass

    def _claim_slot(self, sid: str, slot: float) -> bool:
        """Atomically mark a scheduled slot as handled; guarantees no duplicate instances."""
        slot_int = int(round(slot))
        claimed = {"ok": False}

        def _apply(s: dict[str, Any]) -> dict[str, Any]:
            fired = [int(x) for x in (s.get("fired") or [])]
            if slot_int in fired:
                return s
            fired.append(slot_int)
            s["fired"] = sorted(fired)[-200:]
            claimed["ok"] = True
            return s

        try:
            self.store.mutate(sid, _apply)
        except KeyError:
            return False
        return bool(claimed["ok"])

    # ---- manual run --------------------------------------------------------
    def manual_run(self, schedule_id: str, *, force: bool = False, now: float | None = None) -> dict[str, Any]:
        ts = float(now) if now is not None else float(self._now())
        with self.store.dispatch_lock(schedule_id):
            sched = self.store.get(schedule_id)
            _, spent, unfinished = self._refresh_runs(sched)
            if unfinished:
                raise ValueError("上一次执行尚未完成，不能重复启动同一计划。")
            per_run = float(sched["per_run_cost_usd"])
            total = sched.get("total_budget_usd")
            if not force:
                exhausted, why = self._global_budget_exhausted()
                if exhausted:
                    raise ValueError(f"全局预算已耗尽（{why}），无法立即执行；等待额度重置或使用 --force 仅记录。")
                if total is not None and spent + per_run > float(total) + 1e-9:
                    raise ValueError(
                        f"累计预算不足（已用 ${spent:.4f} + 本次 ${per_run:.4f} > 上限 ${float(total):.4f}）。")
            run = self._execute_fire(sched, scheduled_for=ts, trigger="manual")
        if run.get("status") == "failed":
            raise ValueError(f"创建任务实例失败：{run.get('error')}")
        return run

    def details(self, schedule_id: str, *, now: float | None = None) -> dict[str, Any]:
        ts = float(now) if now is not None else float(self._now())
        with self.store.dispatch_lock(schedule_id):
            sched = self.store.get(schedule_id)
            runs, spent, unfinished = self._refresh_runs(sched)
        cursor = ts
        next_at: float | None = None
        try:
            next_at = next_occurrence(sched, cursor)
        except ValueError:
            next_at = None
        return {
            **sched,
            "spent_usd": spent,
            "remaining_budget_usd": (
                round(max(0.0, float(sched["total_budget_usd"]) - spent), 6)
                if sched.get("total_budget_usd") is not None else None
            ),
            "unfinished_runs": unfinished,
            "next_run_at": next_at if sched.get("enabled", True) else None,
            "runs": runs[-50:],
            "runs_count": len(runs),
        }
