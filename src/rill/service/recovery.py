"""Failure classification, bounded retry policy and checkpoint health for automation tasks.

Design rules (see Phase 3 P0-2):
- Recovery always inherits the original goal, latest goal version, consumed budget,
  remaining time, acceptance criteria and authorization scope — it never resets a
  task's budget by restarting it.
- A task that already started executing is never retried automatically: an operation
  with uncertain external side effects must be reviewed by the user first.
- User stops (`stopped`) and explicit pauses are never auto-resumed.
- Waiting-for-approval and completed tasks are left exactly as they are.
- A corrupt checkpoint raises a clear error instead of silently resetting progress.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from rill.core.fs import read_json_retry, write_json_atomic

RETRY_STATE_VERSION = 1
MAX_HISTORY = 50

CATEGORY_LABELS: dict[str, str] = {
    "completed": "任务已完成，不会重复执行。",
    "waiting_approval": "等待用户审批或验收；重启不会改变该状态。",
    "user_stopped": "用户已主动停止；不会自动恢复。",
    "user_paused": "用户已主动暂停；需手动恢复。",
    "worker_interrupted": "执行中断（Worker 退出或任务进程异常结束）；请核对工作区后再手动恢复，不会自动重放。",
    "auto_recover_disabled": "自动恢复已关闭；等待用户手动恢复。",
    "budget_exhausted": "预算已耗尽；暂停并等待用户重新授权，重启不会重置已用预算。",
    "auth_failed": "模型认证失败：请检查 API Key、模型别名与 api_base 配置；不会自动重试。",
    "rate_limited": "模型服务限流；按服务端等待指示与指数退避有限重试。",
    "provider_unavailable": "模型服务暂时不可用；按指数退避有限重试。",
    "checkpoint_corrupt": "检查点文件损坏；已停止恢复并明确报错，不会静默重置进度。",
    "execution_failed": "任务执行失败；请查看日志与工作区状态。",
    "blocked": "目标受阻；等待用户处理。",
    "paused": "任务已暂停；等待用户手动恢复。",
    "pending": "任务排队中；等待 Worker 领取。",
    "running": "任务正在执行。",
    "unknown": "状态未知；请检查任务记录。",
}

_AUTH_TOKENS = ("401", "403", "unauthorized", "authentication", "invalid api key", "invalid_api_key",
                "invalid x-api-key", "api key", "认证", "鉴权", "incorrect api key")
_RATE_TOKENS = ("429", "rate limit", "rate_limit", "too many requests", "限流")
_UNAVAILABLE_TOKENS = ("500", "502", "503", "504", "5xx", "timeout", "timed out", "time out",
                       "connection", "network", "unreachable", "refused", "overloaded", "unavailable",
                       "stream interrupted", "stream failure", "模型服务")
_BUDGET_TOKENS = ("budget_exhausted", "stopped_max_cost", "completed_cost_budget", "completed_budget",
                  "max_cost", "budget cap", "cost ceiling", "零预算", "预算耗尽", "预算")
_CHECKPOINT_TOKENS = ("checkpoint", "检查点")


def recovery_path(state_path: Path | str) -> Path:
    return Path(state_path).parent / "recovery.json"


def default_retry_state(task_id: str | None = None) -> dict[str, Any]:
    return {
        "version": RETRY_STATE_VERSION,
        "task_id": task_id,
        "attempts": 0,
        "next_retry_at": None,
        "last_failure": None,
        "history": [],
    }


def load_retry_state(state_path: Path | str) -> dict[str, Any]:
    data = read_json_retry(recovery_path(state_path), default=None)
    if not isinstance(data, dict):
        return default_retry_state()
    out = default_retry_state(str(data.get("task_id") or "") or None)
    out.update({k: data[k] for k in out if k in data})
    if not isinstance(out.get("history"), list):
        out["history"] = []
    try:
        out["attempts"] = int(out.get("attempts") or 0)
    except (TypeError, ValueError):
        out["attempts"] = 0
    return out


def save_retry_state(state_path: Path | str, state: dict[str, Any]) -> None:
    state["version"] = RETRY_STATE_VERSION
    history = state.get("history")
    if isinstance(history, list) and len(history) > MAX_HISTORY:
        state["history"] = history[-MAX_HISTORY:]
    write_json_atomic(recovery_path(state_path), state, indent=2)


def clear_retry_state(state_path: Path | str) -> None:
    """Reset automatic-retry bookkeeping after an explicit user resume."""
    state = load_retry_state(state_path)
    state.update({"attempts": 0, "next_retry_at": None, "last_failure": None})
    save_retry_state(state_path, state)


def _text(*parts: Any) -> str:
    return " ".join(str(p) for p in parts if p).lower()


def classify_failure(
    *,
    raw_status: str = "",
    stop_reason: str = "",
    error: str = "",
    status_reason: str = "",
) -> str:
    """Map a failed run's textual signals to a stable failure category."""
    text = _text(raw_status, stop_reason, error, status_reason)
    if any(tok in text for tok in _CHECKPOINT_TOKENS):
        return "checkpoint_corrupt"
    if any(tok in text for tok in _BUDGET_TOKENS):
        return "budget_exhausted"
    if any(tok in text for tok in _AUTH_TOKENS):
        return "auth_failed"
    if any(tok in text for tok in _RATE_TOKENS):
        return "rate_limited"
    if any(tok in text for tok in _UNAVAILABLE_TOKENS):
        return "provider_unavailable"
    return "execution_failed"


def backoff_delay(attempt: int, *, base_s: float = 5.0, max_s: float = 300.0) -> float:
    """Exponential backoff for retry number ``attempt`` (1-based)."""
    exponent = max(0, int(attempt) - 1)
    return float(min(float(max_s), float(base_s) * (2 ** min(exponent, 16))))


def decide_retry(
    kind: str,
    attempts: int,
    worker_cfg: dict[str, Any],
    *,
    started: bool,
    retry_after_s: float | None = None,
) -> dict[str, Any]:
    """Decide whether a failure may be retried automatically.

    Returns ``{"retryable", "auto_retry", "delay_s", "reason"}``.
    """
    if kind in ("completed", "waiting_approval", "user_stopped", "user_paused", "blocked"):
        return {"retryable": False, "auto_retry": False, "delay_s": None, "reason": CATEGORY_LABELS.get(kind, kind)}
    if kind in ("auth_failed", "budget_exhausted", "checkpoint_corrupt"):
        return {"retryable": False, "auto_retry": False, "delay_s": None, "reason": CATEGORY_LABELS[kind]}
    retryable = kind in ("rate_limited", "provider_unavailable", "execution_failed")
    if not retryable:
        return {"retryable": False, "auto_retry": False, "delay_s": None, "reason": CATEGORY_LABELS.get(kind, kind)}
    if started:
        # An op that may have touched the outside world is never replayed without review.
        return {
            "retryable": True, "auto_retry": False, "delay_s": None,
            "reason": "任务已开始执行，为避免重复不确定的外部操作不会自动重试；请核对工作区后手动恢复。",
        }
    max_retries = int(worker_cfg.get("max_retries") or 0)
    if attempts >= max_retries:
        return {
            "retryable": True, "auto_retry": False, "delay_s": None,
            "reason": f"已达到最大自动重试次数（{max_retries}），停止重试并等待用户处理。",
        }
    base = float(worker_cfg.get("retry_backoff_base_s") or 5.0)
    cap = float(worker_cfg.get("retry_backoff_max_s") or 300.0)
    delay = backoff_delay(attempts + 1, base_s=base, max_s=cap)
    if kind == "rate_limited" and retry_after_s is not None:
        # Respect the server's Retry-After, bounded by the retry cap.
        delay = float(min(cap, max(float(retry_after_s), delay if retry_after_s <= 0 else 0.0)))
        delay = max(0.0, delay)
    return {
        "retryable": True, "auto_retry": True, "delay_s": round(delay, 3),
        "reason": f"计划第 {attempts + 1} 次自动重试（延迟 {delay:g}s）。",
    }


def record_failure(
    state_path: Path | str,
    *,
    task_id: str | None,
    kind: str,
    message: str,
    retryable: bool,
    auto_retry: bool,
    delay_s: float | None = None,
    next_retry_at: float | None = None,
    exit_code: int | None = None,
    raw_status: str = "",
    stop_reason: str = "",
    retry_after_s: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Persist a failure entry; returns the updated retry state."""
    ts = now if now is not None else time.time()
    state = load_retry_state(state_path)
    if task_id:
        state["task_id"] = task_id
    if auto_retry:
        state["attempts"] = int(state.get("attempts") or 0) + 1
    state["next_retry_at"] = next_retry_at
    failure = {
        "at": round(ts, 3),
        "kind": kind,
        "message": message[:1000],
        "retryable": bool(retryable),
        "auto_retry": bool(auto_retry),
        "delay_s": delay_s,
        "exit_code": exit_code,
        "raw_status": raw_status,
        "stop_reason": stop_reason[:500],
        "retry_after_s": retry_after_s,
    }
    state["last_failure"] = failure
    state.setdefault("history", []).append(failure)
    save_retry_state(state_path, state)
    return state


def checkpoint_path_for(state_path: Path | str) -> Path:
    return Path(state_path).with_name("campaign_state.json")


def checkpoint_health(state_path: Path | str) -> dict[str, Any]:
    """Inspect a campaign checkpoint without trusting or rewriting it."""
    path = checkpoint_path_for(state_path)
    info: dict[str, Any] = {
        "path": str(path), "exists": path.is_file(), "valid": False, "error": None,
        "last_completed_wave": None, "waves": 0, "updated_at": None,
    }
    if not path.is_file():
        info["valid"] = True  # no checkpoint yet is normal for a task on its first wave
        return info
    try:
        info["updated_at"] = path.stat().st_mtime
    except OSError:
        pass
    data = read_json_retry(path, default=None)
    if data is None:
        info["error"] = f"检查点文件损坏或无法读取：{path}"
        return info
    if not isinstance(data, dict) or not isinstance(data.get("waves"), list):
        info["error"] = f"检查点格式无效（缺少 waves 列表）：{path}"
        return info
    info["valid"] = True
    info["waves"] = len(data["waves"])
    try:
        info["last_completed_wave"] = int(data.get("last_completed_wave") or 0)
    except (TypeError, ValueError):
        info["last_completed_wave"] = 0
    return info


def latest_wave_failure_text(state_path: Path | str) -> str:
    """Return recent text from the latest campaign wave logs to classify root causes."""
    meta_dir = Path(state_path).parent
    waves_root = meta_dir.parent / "waves"
    if not waves_root.is_dir():
        return ""
    dirs = sorted((p for p in waves_root.glob("wave_*") if p.is_dir()), key=lambda p: p.name)
    for d in reversed(dirs[-3:]):
        for rel in ("log/result.md", "log/harness.log"):
            f = d / rel
            if f.is_file():
                try:
                    text = f.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if text.strip():
                    return text[-4000:]
    return ""


def classify_task_outcome(
    rec: Any,
    retry_state: dict[str, Any] | None = None,
    *,
    state_path: Path | str | None = None,
) -> dict[str, Any]:
    """Build a recovery view for a TaskRecord (or dict) plus persisted retry state."""
    data: dict[str, Any]
    if hasattr(rec, "to_dict"):
        data = rec.to_dict()
    elif isinstance(rec, dict):
        data = rec
    else:
        data = {}
    status = str(data.get("status") or "unknown")
    summary = data.get("summary") or {}
    status_reason = str(data.get("status_reason") or "")
    raw_status = str(summary.get("raw_status") or "")
    stop_reason = str(summary.get("stop_reason") or "")
    state_path = Path(state_path) if state_path is not None else None
    if state_path is None and data.get("session_dir"):
        meta = "campaign_meta" if data.get("kind") == "campaign" else "rill_meta"
        state_path = Path(data["session_dir"]) / meta / "task_state.json"
    retry_state = retry_state if retry_state is not None else (
        load_retry_state(state_path) if state_path is not None and state_path.exists() else default_retry_state()
    )
    last_failure = retry_state.get("last_failure")

    if status in ("pending", "running", "settling", "idle"):
        category = status
    elif status == "completed":
        category = "completed"
    elif status == "waiting_approval":
        category = "waiting_approval"
    elif status == "blocked":
        category = "blocked"
    elif status == "stopped":
        category = "user_stopped"
    elif status == "paused":
        cancel_reason = str(summary.get("cancel_reason") or "")
        recovery_reason = str(summary.get("recovery_reason") or "")
        if cancel_reason == "user_pause":
            category = "user_paused"
        elif cancel_reason == "worker_shutdown" or recovery_reason in ("worker_interrupted", "worker_shutdown", "child_exited"):
            category = "worker_interrupted"
        elif recovery_reason == "auto_recover_disabled":
            category = "auto_recover_disabled"
        else:
            kind = classify_failure(raw_status=raw_status, stop_reason=stop_reason, status_reason=status_reason)
            category = kind if kind != "execution_failed" else "paused"
    elif status == "failed":
        category = classify_failure(
            raw_status=raw_status, stop_reason=stop_reason, status_reason=status_reason,
            error=str((last_failure or {}).get("message") or ""),
        )
        if category == "execution_failed" and state_path is not None:
            wave_text = latest_wave_failure_text(state_path)
            if wave_text:
                category = classify_failure(raw_status=raw_status, stop_reason=stop_reason, error=wave_text)
        if category == "execution_failed" and last_failure and last_failure.get("kind"):
            category = str(last_failure["kind"])
    else:
        category = "unknown"

    retryable = category in ("rate_limited", "provider_unavailable", "execution_failed")
    auto_retry = bool(retry_state.get("next_retry_at")) and status in ("paused", "failed")
    message = CATEGORY_LABELS.get(category, CATEGORY_LABELS["unknown"])
    if last_failure and last_failure.get("message") and status == "failed":
        message = f"{message} 最近错误：{last_failure['message'][:300]}"
    view: dict[str, Any] = {
        "category": category,
        "label": message,
        "retryable": retryable,
        "auto_retry": auto_retry,
        "attempts": int(retry_state.get("attempts") or 0),
        "next_retry_at": retry_state.get("next_retry_at"),
        "last_failure": last_failure,
        "history_count": len(retry_state.get("history") or []),
        "history": [h for h in (retry_state.get("history") or []) if isinstance(h, dict)][-20:],
    }
    if state_path is not None:
        view["checkpoint"] = checkpoint_health(state_path)
    return view
