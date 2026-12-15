"""Stagnation & Loop Guard (L2 Optional Feedback Policy).

Cleanly separates:
  1. Objective Stagnation Facts (`stagnation_events` + journal event `stagnation_fact`) —
     pure measurement of repeated identical commands, error streaks, or zero-novelty plateaus.
  2. Optional Strategy-Shift Nudge (`emit_strategy_nudge=True` by default for compatibility;
     set `emit_strategy_nudge=False` for objective-feedback-only research baselines).
  3. Circuit Breaker (`hard_stop_nudges > 0`) — hard safety rail against runaway loops.
"""
from __future__ import annotations

import hashlib
import re
import time
from collections import deque
from pathlib import Path
from typing import Any


def _normalize_cmd(cmd: str) -> str:
    s = re.sub(r"\s+", " ", cmd.strip())
    return s[:200]


def _sha_short(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


class StuckGuardModule:
    def __init__(
        self,
        *,
        repeat_threshold: int = 3,
        error_streak_threshold: int = 4,
        cooldown_turns: int = 3,
        hard_stop_nudges: int = 0,
        emit_strategy_nudge: bool = True,
    ) -> None:
        self.repeat_threshold = repeat_threshold
        self.error_streak_threshold = error_streak_threshold
        self.cooldown_turns = cooldown_turns
        self.hard_stop_nudges = max(0, int(hard_stop_nudges))
        self.emit_strategy_nudge = bool(emit_strategy_nudge)
        self.history: deque[tuple[str, int, str]] = deque(maxlen=12)
        self.error_streak = 0
        self.seen_outputs: set[str] = set()
        self.no_novelty_calls = 0
        self.last_nudge_turn = -999
        self.nudges_sent = 0
        self.consecutive_nudges = 0
        self.stuck_triggered = False
        self.should_abort = False
        self.abort_reason: str | None = None
        self.stagnation_events: list[dict[str, Any]] = []

    def on_bash_detail(self, cmd: str, rc: int, dur: float, outfile: Path, text: str) -> str | None:
        norm = _normalize_cmd(cmd)
        out_h = _sha_short(text[:4000])
        self.history.append((norm, rc, out_h))
        if rc != 0:
            self.error_streak += 1
        else:
            self.error_streak = 0

        if out_h in self.seen_outputs:
            self.no_novelty_calls += 1
        else:
            self.seen_outputs.add(out_h)
            self.no_novelty_calls = 0
            if rc == 0:
                self.consecutive_nudges = 0
        return None

    def post_turn(self, agent: Any) -> str | None:
        turn = int((agent.meta or {}).get("turn", 0))
        if turn - self.last_nudge_turn < self.cooldown_turns:
            return None

        reason = self.detect_reason()
        if not reason:
            return None

        self.last_nudge_turn = turn
        self.nudges_sent += 1
        self.consecutive_nudges += 1
        self.stuck_triggered = True
        ev = {
            "ts": round(time.time(), 3),
            "turn": turn,
            "reason": reason,
            "consecutive": self.consecutive_nudges,
            "strategy_nudge_emitted": self.emit_strategy_nudge,
        }
        self.stagnation_events.append(ev)
        if hasattr(agent, "journal"):
            try:
                agent.journal("stagnation_fact", **ev)
            except Exception:
                pass

        if self.hard_stop_nudges > 0 and self.consecutive_nudges >= self.hard_stop_nudges:
            self.should_abort = True
            self.abort_reason = f"persistent loop after {self.consecutive_nudges} nudges ({reason})"
            if hasattr(agent, "_stuck_abort_reason"):
                agent._stuck_abort_reason = self.abort_reason
            return (
                f"[harness] circuit breaker tripped ({self.abort_reason}): stopping cleanly "
                "so you can persist verified state and hand off."
            )
        if not self.emit_strategy_nudge:
            return f"[harness] stagnation fact: {reason}."
        return (
            f"[harness] stagnation detected ({reason}). Step back: check whether an earlier assumption "
            "was an unverified Hypothesis rather than an Observed fact, and consider pivoting strategy."
        )

    def detect_reason(self) -> str | None:
        if len(self.history) >= self.repeat_threshold:
            tail = list(self.history)[-self.repeat_threshold:]
            if len({(c, h) for c, _, h in tail}) == 1:
                return f"same command & output repeated {self.repeat_threshold}x"
            if len({h for _, _, h in tail}) == 1 and tail[-1][1] != 0:
                return f"identical error output repeated {self.repeat_threshold}x"

        if self.error_streak >= self.error_streak_threshold:
            return f"{self.error_streak} consecutive failing commands"

        if self.no_novelty_calls >= max(self.repeat_threshold + 1, 4):
            return f"{self.no_novelty_calls} consecutive calls with no new output"

        return None
