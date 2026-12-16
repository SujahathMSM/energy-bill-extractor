"""Protection for a public deployment: API keys, rate limits, a concurrency cap, a spend cap.

Everything here keeps its state in memory, in one process. That is enough for a single
instance (the Render blueprint runs one). With several instances or workers each one enforces
its own limits, so the effective limits multiply; move the counters to Redis at that point.
See DECISIONS.md.
"""

import asyncio
import hashlib
import hmac
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

# ---------------------------------------------------------------- API keys


def key_id(key: str) -> str:
    """A short, stable, non-reversible name for a key: safe to log and use as a label."""
    return "key_" + hashlib.sha256(key.encode()).hexdigest()[:8]


def presented_key(headers: Mapping[str, str]) -> str | None:
    """The key a request carries: `Authorization: Bearer <key>` or `X-API-Key: <key>`."""
    scheme, _, token = headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return headers.get("x-api-key", "").strip() or None


class ApiKeys:
    def __init__(self, keys: list[str]) -> None:
        self._keys = [(k.encode(), key_id(k)) for k in keys]

    @property
    def enabled(self) -> bool:
        return bool(self._keys)

    def identify(self, presented: str | None) -> str | None:
        """The key's id when it is valid, else None.

        Every configured key is compared in constant time, so the response time says nothing
        about how close a guess was or which key it resembled.
        """
        if not presented:
            return None
        given = presented.encode()
        match = None
        for key, kid in self._keys:
            if hmac.compare_digest(given, key):
                match = kid
        return match


# ---------------------------------------------------------------- rate limits


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    limit: int  # the per-minute limit, for the X-RateLimit-* headers (0 = none)
    remaining: int
    retry_after: int = 0  # seconds, when refused
    window: str = ""  # "minute" or "day", when refused


class RateLimiter:
    """Sliding-window limits per client: at most N requests in any 60 s and M in any 24 h.

    Each client keeps the timestamps of its recent requests, at most max(N, M) of them, so
    memory is bounded per client; idle clients are swept out once a minute.
    """

    WINDOWS = (("minute", 60.0), ("day", 86_400.0))

    def __init__(
        self, per_minute: int, per_day: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.limits = {"minute": per_minute, "day": per_day}
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._next_sweep = clock() + 60

    @property
    def enabled(self) -> bool:
        return any(self.limits.values())

    @property
    def _horizon(self) -> float:
        return max((span for name, span in self.WINDOWS if self.limits[name]), default=0.0)

    def hit(self, client: str) -> RateDecision:
        """Count one request from `client`, unless it is over a limit."""
        per_minute = self.limits["minute"]
        if not self.enabled:
            return RateDecision(True, 0, 0)
        now = self.clock()
        self._sweep(now)
        hits = self._hits.setdefault(client, deque())
        while hits and now - hits[0] >= self._horizon:
            hits.popleft()

        for name, span in self.WINDOWS:
            limit = self.limits[name]
            if limit and self._count(hits, now, span) >= limit:
                # The request that frees a slot is the limit-th most recent one ageing out.
                retry = span - (now - hits[-limit])
                return RateDecision(
                    False, per_minute, 0, retry_after=max(1, int(retry + 0.999)), window=name
                )

        hits.append(now)
        remaining = per_minute - self._count(hits, now, 60.0) if per_minute else 0
        return RateDecision(True, per_minute, max(0, remaining))

    @staticmethod
    def _count(hits: deque[float], now: float, span: float) -> int:
        count = 0
        for stamp in reversed(hits):
            if now - stamp >= span:
                break
            count += 1
        return count

    def _sweep(self, now: float) -> None:
        if now < self._next_sweep:
            return
        self._next_sweep = now + 60
        horizon = self._horizon
        for client in [c for c, h in self._hits.items() if not h or now - h[-1] >= horizon]:
            del self._hits[client]

    def __len__(self) -> int:
        return len(self._hits)


# ---------------------------------------------------------------- concurrency


class ServerBusyError(RuntimeError):
    """Every model-call slot stayed busy for the whole queue timeout."""


class ConcurrencyLimit:
    """At most `slots` extractions at once; the rest wait up to `wait_s` for a slot."""

    def __init__(self, slots: int, wait_s: float) -> None:
        self.slots = slots
        self.wait_s = wait_s
        self.in_flight = 0
        self._sem = asyncio.Semaphore(slots)

    @asynccontextmanager
    async def slot(self):
        if self._sem.locked():
            try:
                await asyncio.wait_for(self._sem.acquire(), timeout=self.wait_s)
            except TimeoutError as exc:
                raise ServerBusyError("All extraction slots are busy.") from exc
        else:
            await self._sem.acquire()
        self.in_flight += 1
        try:
            yield
        finally:
            self.in_flight -= 1
            self._sem.release()


# ---------------------------------------------------------------- daily budget


class DailyBudget:
    """Estimated model spend per UTC day, with a hard stop at `limit_usd` (0 = no limit).

    The check happens before a request starts, so requests already running can take the day
    slightly over the limit: at most the concurrency cap times the cost of one bill.
    """

    def __init__(
        self, limit_usd: float, now: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self.limit_usd = limit_usd
        self.now = now
        self._day = now().date()
        self._spent = 0.0

    def _roll(self) -> None:
        today = self.now().date()
        if today != self._day:
            self._day, self._spent = today, 0.0

    @property
    def spent_usd(self) -> float:
        self._roll()
        return self._spent

    @property
    def exhausted(self) -> bool:
        return self.limit_usd > 0 and self.spent_usd >= self.limit_usd

    def add(self, usd: float) -> None:
        self._roll()
        self._spent += usd

    def seconds_until_reset(self) -> int:
        now = self.now()
        midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), UTC)
        return max(1, int((midnight - now).total_seconds()))


# ---------------------------------------------------------------- bundle


@dataclass
class Guard:
    keys: ApiKeys
    limiter: RateLimiter
    concurrency: ConcurrencyLimit
    budget: DailyBudget
    metrics_token: str | None = None

    @classmethod
    def from_settings(cls, settings) -> "Guard":
        return cls(
            keys=ApiKeys(settings.api_key_list),
            limiter=RateLimiter(settings.rate_limit_per_minute, settings.rate_limit_per_day),
            concurrency=ConcurrencyLimit(
                settings.max_concurrent_extractions, settings.queue_timeout_s
            ),
            budget=DailyBudget(settings.daily_budget_usd),
            metrics_token=settings.metrics_token,
        )

    def may_read_metrics(self, headers: Mapping[str, str]) -> bool:
        """The metrics token when one is set; otherwise any API key; otherwise open."""
        presented = presented_key(headers)
        if self.metrics_token:
            return bool(presented) and hmac.compare_digest(
                presented.encode(), self.metrics_token.encode()
            )
        if self.keys.enabled:
            return self.keys.identify(presented) is not None
        return True
