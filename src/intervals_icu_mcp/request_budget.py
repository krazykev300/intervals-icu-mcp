"""Request limits shared by every Intervals.icu call in this process.

Two things, both kept out of `client.py` so the client stays a thin HTTP layer:

- **A cap on concurrent requests per identity.** One `icu_get_athlete_state`
  fans out to wellness, events, activities, curves, settings, the forecast and
  up to 12 stream reads. Several of those at once from one athlete should queue
  here rather than arrive at Intervals.icu together. The slot is keyed by
  `credential_key` plus the athlete id, like every other per-athlete state.
- **The OAuth app quota.** Sign-ins (backlog 5.1) share the app's limits on
  Intervals.icu Manage App: 8,000 requests a UTC day (100 per user, minimum
  8,000) and 2,500 per rolling 15 minutes, across every signed-in athlete.
  API-key and link-token calls do not use it. Each OAuth request is counted
  here, and a warning is logged once per window when use passes
  `QUOTA_WARN_RATIO` of either limit. The count holds no athlete data.
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from collections import deque
from datetime import UTC, datetime

from .auth import ICUConfig
from .identity import credential_key

logger = logging.getLogger(__name__)

# Requests one identity may have in flight at once; the rest wait their turn.
MAX_CONCURRENT_PER_ATHLETE = 4

# Intervals.icu Manage App limits for an OAuth app (shared by all sign-ins).
APP_DAILY_LIMIT = 8000
APP_WINDOW_LIMIT = 2500
APP_WINDOW_SECONDS = 15 * 60
QUOTA_WARN_RATIO = 0.8

# Semaphores are bound to the event loop that first waits on them, so keep one
# table per loop (tests run many loops; the server runs one).
_slots: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[str, str], asyncio.Semaphore]
] = weakref.WeakKeyDictionary()


def athlete_slot(config: ICUConfig) -> asyncio.Semaphore:
    """The concurrency slot for this credential and athlete."""
    loop = asyncio.get_running_loop()
    table = _slots.setdefault(loop, {})
    key = (credential_key(config), config.intervals_icu_athlete_id)
    slot = table.get(key)
    if slot is None:
        slot = asyncio.Semaphore(MAX_CONCURRENT_PER_ATHLETE)
        table[key] = slot
    return slot


class AppQuota:
    """Counts OAuth requests against the app's daily and 15-minute limits."""

    def __init__(
        self,
        *,
        daily_limit: int = APP_DAILY_LIMIT,
        window_limit: int = APP_WINDOW_LIMIT,
        window_seconds: float = APP_WINDOW_SECONDS,
        warn_ratio: float = QUOTA_WARN_RATIO,
    ) -> None:
        self.daily_limit = daily_limit
        self.window_limit = window_limit
        self.window_seconds = window_seconds
        self.warn_ratio = warn_ratio
        self._day: str = ""
        self._day_count = 0
        self._day_warned = False
        self._window: deque[float] = deque()
        self._window_warned_until = 0.0

    def record(self, now: float | None = None) -> list[str]:
        """Count one request; return the warnings this request triggered."""
        now = time.time() if now is None else now
        day = datetime.fromtimestamp(now, UTC).date().isoformat()
        if day != self._day:
            self._day, self._day_count, self._day_warned = day, 0, False
        self._day_count += 1
        while self._window and self._window[0] <= now - self.window_seconds:
            self._window.popleft()
        self._window.append(now)

        warnings: list[str] = []
        if not self._day_warned and self._day_count >= self.daily_limit * self.warn_ratio:
            self._day_warned = True
            warnings.append(
                f"Intervals.icu OAuth app used {self._day_count} of {self.daily_limit} "
                "requests today (UTC); requests fail with 429 once the limit is reached."
            )
        window_count = len(self._window)
        if now >= self._window_warned_until and window_count >= self.window_limit * self.warn_ratio:
            self._window_warned_until = now + self.window_seconds
            minutes = round(self.window_seconds / 60)
            warnings.append(
                f"Intervals.icu OAuth app used {window_count} of {self.window_limit} "
                f"requests in the last {minutes} minutes."
            )
        for message in warnings:
            logger.warning(message)
        return warnings

    def snapshot(self, now: float | None = None) -> dict[str, int]:
        """Current counts, for diagnostics."""
        now = time.time() if now is None else now
        today = datetime.fromtimestamp(now, UTC).date().isoformat()
        recent = sum(1 for t in self._window if t > now - self.window_seconds)
        return {
            "today": self._day_count if today == self._day else 0,
            "daily_limit": self.daily_limit,
            "last_window": recent,
            "window_limit": self.window_limit,
        }


app_quota = AppQuota()
