"""Network calls to key servers without freezing anything: a small shared thread pool, retries with exponential
backoff and jitter, and a circuit breaker per server.

Key server requests are blocking HTTP calls, so they run on a few worker threads (blocking I/O releases the GIL;
threads are the right tool here, unlike for per-frame work). The GUI and `can-mcp` submit work with `submit()` and
await the returned future (`asyncio.wrap_future`); `offload()` does that for functions marked `remote` (the
seed/key and proof-of-ownership functions of a security profile), and simply calls the others.

- `RetryPolicy`: how long one attempt may take, and how often and how long to wait before trying again after a
  network error, an HTTP 5xx or a 429. An HTTP `Retry-After` header (RFC 9110 §10.2.3, seconds or an HTTP date) is
  honoured, capped at `max_delay`.
- `CircuitBreaker`: after `failures` failed requests in a row the server is not asked for `open_for` seconds, so a
  dead server costs one timeout, not one per request; then one request is let through to probe it.

Nothing that runs per frame waits here: SecOC keys are fetched ahead (`prefetch`) and held in memory.
"""

import asyncio
import concurrent.futures
import datetime
import email.utils
import inspect
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

WORKERS = 4  # Requests in flight at once, for all key servers together


@dataclass
class RetryPolicy:
    timeout: float = 5.0  # Seconds for one attempt
    retries: int = 2  # Further attempts after the first, on network errors, 5xx and 429
    backoff: float = 0.5  # Seconds before the first retry; doubled for each further one
    max_delay: float = 8.0  # The longest wait between attempts, Retry-After included
    jitter: float = 0.25  # Up to this fraction of the wait is added at random (servers are not hit in step)

    def delay(self, attempt: int, retry_after: Optional[float] = None, rand: Callable[[], float] = random.random):
        """Seconds to wait before retry number `attempt` (1 for the first retry)."""
        if retry_after is not None:
            return min(max(0.0, retry_after), self.max_delay)
        wait = min(self.backoff * 2 ** (attempt - 1), self.max_delay)
        return min(wait * (1 + self.jitter * rand()), self.max_delay)


def parse_retry_after(value: Optional[str], now: Optional[float] = None) -> Optional[float]:
    """Seconds to wait from a Retry-After header: delay-seconds or an HTTP date. None when absent or unreadable."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return max(0.0, when.timestamp() - (time.time() if now is None else now))


@dataclass
class CircuitBreaker:
    failures: int = 3  # Failed requests in a row that open the circuit
    open_for: float = 30.0  # Seconds the server is not asked once open
    clock: Callable[[], float] = time.monotonic
    _count: int = field(default=0, init=False)
    _opened: Optional[float] = field(default=None, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    @property
    def state(self) -> str:
        """'closed' (asking), 'open' (not asking) or 'half-open' (the next request probes the server)."""
        with self._lock:
            return self._state()

    def _state(self) -> str:
        if self._opened is None:
            return 'closed'
        return 'open' if self.clock() - self._opened < self.open_for else 'half-open'

    def remaining(self) -> float:
        """Seconds until the server is asked again (0 when it may be asked now)."""
        with self._lock:
            if self._opened is None:
                return 0.0
            return max(0.0, self.open_for - (self.clock() - self._opened))

    def allow(self) -> bool:
        with self._lock:
            state = self._state()
            if state == 'half-open':
                self._opened = self.clock()  # One probe; the others wait for its outcome
                return True
            return state == 'closed'

    def success(self) -> None:
        with self._lock:
            self._count, self._opened = 0, None

    def failure(self) -> None:
        with self._lock:
            self._count += 1
            if self._count >= self.failures:
                self._opened = self.clock()


_pool: Optional[concurrent.futures.ThreadPoolExecutor] = None
_pool_lock = threading.Lock()


def pool() -> concurrent.futures.ThreadPoolExecutor:
    """The shared pool for key server requests (created on first use)."""
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = concurrent.futures.ThreadPoolExecutor(WORKERS, thread_name_prefix='key-server')
        return _pool


def submit(function: Callable[..., Any], *args: Any, **kwargs: Any) -> concurrent.futures.Future:
    return pool().submit(function, *args, **kwargs)


def shutdown(wait: bool = True) -> None:
    """Stop the pool's threads (queued requests are cancelled); the next `submit` starts a new pool."""
    global _pool
    with _pool_lock:
        current, _pool = _pool, None
    if current is not None:
        current.shutdown(wait=wait, cancel_futures=True)


def remote(function: Callable) -> Callable:
    """Mark a function that may wait for a key server, so `offload` runs it on the pool."""
    function.remote = True  # type: ignore[attr-defined]
    return function


async def offload(function: Callable[..., Any], *args: Any) -> Any:
    """Call `function`: on the pool when it is marked `remote` (the event loop stays free meanwhile), directly
    otherwise; an awaitable result is awaited."""
    if getattr(function, 'remote', False):
        result = await asyncio.wrap_future(submit(function, *args))
    else:
        result = function(*args)
    if inspect.isawaitable(result):
        result = await result
    return result
