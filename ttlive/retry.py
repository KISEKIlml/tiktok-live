"""Bounded reconnection episodes; all times are caller-supplied monotonic time."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class RetryBudget:
    window_seconds: float = 120
    stable_seconds: float = 60
    max_attempts: int = 5
    deadline: float | None = None
    attempts: int = 0
    stable_since: float | None = None

    def begin(self, now: float) -> None:
        # A momentary recovery does not create a new budget on the next drop.
        if self.deadline is None:
            self.deadline = now + self.window_seconds
            self.attempts = 0
        self.stable_since = None

    def remaining(self, now: float) -> float:
        return max(0.0, (self.deadline if self.deadline is not None else now) - now)

    def take_attempt(self, now: float) -> bool:
        if self.deadline is None:
            self.begin(now)
        if self.attempts >= self.max_attempts or self.remaining(now) <= 0:
            return False
        self.attempts += 1
        return True

    def recovered(self, now: float) -> None:
        if self.deadline is not None:
            self.stable_since = now

    def observe_stable(self, now: float) -> bool:
        if self.deadline is None or self.stable_since is None:
            return False
        if now - self.stable_since < self.stable_seconds:
            return False
        self.deadline = None
        self.attempts = 0
        self.stable_since = None
        return True

    def snapshot(self, now: float) -> dict:
        return {
            "episode_active": self.deadline is not None,
            "remaining_seconds": round(self.remaining(now), 1) if self.deadline is not None else None,
            "episode_attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "stable_reset_seconds": self.stable_seconds,
            "provisional_recovery": self.stable_since is not None,
        }
