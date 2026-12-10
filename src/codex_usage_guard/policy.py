"""Budget decisions from Codex's reported account and thread usage."""

from dataclasses import dataclass, field


class UsageUnavailable(ValueError):
    """The account response cannot establish a weekly Codex window."""


@dataclass(frozen=True)
class WeeklyReading:
    account_id: str | None
    used_percent: int
    resets_at: int


def weekly_reading(response: dict) -> WeeklyReading:
    """Select the Codex seven-day window by duration, never by array position."""
    limits = response.get("rateLimitsByLimitId") or {}
    bucket = limits.get("codex") or response.get("rateLimits") or {}
    windows = (bucket.get("primary"), bucket.get("secondary"))
    for window in windows:
        if not isinstance(window, dict):
            continue
        duration = window.get("windowDurationMins")
        used = window.get("usedPercent")
        reset = window.get("resetsAt")
        if (
            duration == 10080
            and isinstance(used, int)
            and 0 <= used <= 100
            and isinstance(reset, int)
        ):
            return WeeklyReading(response.get("accountId"), used, reset)
    raise UsageUnavailable("Codex did not report a usable seven-day quota window")


@dataclass
class GuardPolicy:
    weekly_start: WeeklyReading
    weekly_points: int = 5
    token_budget: int | None = None
    token_start: int = 0
    warn_at: float = 0.8
    wrap_at: float = 0.9
    sent: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        if not isinstance(self.weekly_points, int) or not 2 <= self.weekly_points <= 100:
            raise ValueError("weekly_points must be an integer from 2 to 100")
        if self.token_budget is not None and self.token_budget <= 0:
            raise ValueError("token_budget must be positive")
        if not 0 < self.warn_at < self.wrap_at < 1:
            raise ValueError("require 0 < warn_at < wrap_at < 1")

    @property
    def effective_weekly_wrap_at(self) -> float:
        # Integer quota telemetry cannot represent a threshold between the
        # final integer step and the cap. Reserve one observable point for wrap-up.
        if self.weekly_points >= 2:
            return min(self.wrap_at, (self.weekly_points - 1) / self.weekly_points)
        return self.warn_at

    def evaluate(self, weekly: WeeklyReading, total_tokens: int | None = None) -> list[str]:
        # Some app-server quota responses omit accountId. Treat that field as
        # unknown when either reading omits it; only reject an explicit
        # mismatch between two known account IDs.
        account_changed = (
            weekly.account_id is not None
            and self.weekly_start.account_id is not None
            and weekly.account_id != self.weekly_start.account_id
        )
        if account_changed or weekly.resets_at != self.weekly_start.resets_at:
            raise UsageUnavailable("Codex account or weekly quota window changed during the task")
        if weekly.used_percent < self.weekly_start.used_percent:
            raise UsageUnavailable("weekly usage moved backwards within the same window")
        weekly_fraction = (
            weekly.used_percent - self.weekly_start.used_percent
        ) / self.weekly_points
        token_fraction = 0.0
        if self.token_budget is not None and total_tokens is not None:
            token_fraction = max(0, total_tokens - self.token_start) / self.token_budget
        actions: list[str] = []
        if max(weekly_fraction, token_fraction) >= self.warn_at and "warn" not in self.sent:
            actions.append("warn")
        if (
            weekly_fraction >= self.effective_weekly_wrap_at or token_fraction >= self.wrap_at
        ) and "wrap" not in self.sent:
            actions.append("wrap")
        if max(weekly_fraction, token_fraction) >= 1 and "stop" not in self.sent:
            actions.append("stop")
        self.sent.update(actions)
        return actions
