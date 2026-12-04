"""Key servers without freezing: the pool, retries with backoff, Retry-After, the circuit breaker, cancellation and
the fallback chain over all profiles."""

import asyncio
import email.utils
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from can_explorer.core.security import key_server_io
from can_explorer.core.security.key_server_io import CircuitBreaker, RetryPolicy, parse_retry_after
from can_explorer.core.security.security_profiles import (
    AnyProfile,
    KeyServerProfile,
    KeyServerUnavailable,
    LoadedProfile,
    NoAnswer,
    ProfileRegistry,
    SecurityProfileError,
)
from tests.unit.waiting import wait_until

FAST = RetryPolicy(timeout=2, retries=2, backoff=0.01, max_delay=0.05, jitter=0)


def test_retry_policy_and_retry_after():
    policy = RetryPolicy(backoff=0.5, max_delay=8, jitter=0.25)
    assert policy.delay(1, rand=lambda: 0) == 0.5
    assert policy.delay(3, rand=lambda: 0) == 2.0
    assert policy.delay(3, rand=lambda: 1) == 2.5  # Jitter adds up to a quarter
    assert policy.delay(10, rand=lambda: 1) == 8  # Capped
    assert policy.delay(1, retry_after=3) == 3 and policy.delay(1, retry_after=60) == 8
    assert parse_retry_after('7') == 7.0
    now = time.time()
    assert parse_retry_after(email.utils.formatdate(now + 30, usegmt=True), now) == pytest.approx(30, abs=1)
    assert parse_retry_after(email.utils.formatdate(now - 30, usegmt=True), now) == 0
    assert parse_retry_after('') is None and parse_retry_after('soon') is None


def test_circuit_breaker():
    clock = [0.0]
    breaker = CircuitBreaker(failures=2, open_for=10, clock=lambda: clock[0])
    assert breaker.allow() and breaker.state == 'closed'
    breaker.failure()
    assert breaker.state == 'closed'
    breaker.failure()
    assert breaker.state == 'open' and not breaker.allow() and breaker.remaining() == 10
    clock[0] = 10
    assert breaker.state == 'half-open'
    assert breaker.allow()  # One probe…
    assert not breaker.allow()  # …the others wait for it
    breaker.success()
    assert breaker.state == 'closed' and breaker.allow()


class Flaky(BaseHTTPRequestHandler):
    """A key server answering from a script: each request takes the next (status, headers, delay)."""

    script = []
    requests = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        Flaky.requests.append(self.path)
        status, headers, delay = Flaky.script.pop(0) if Flaky.script else (200, {}, 0)
        time.sleep(delay)
        body = json.dumps({'key': 'abcd'} if status == 200 else {}).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def flaky():
    Flaky.script, Flaky.requests = [], []
    http = ThreadingHTTPServer(('127.0.0.1', 0), Flaky)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{http.server_address[1]}'
    http.shutdown()
    http.server_close()


def test_retries_on_5xx_and_429(flaky):
    Flaky.script = [(500, {}, 0), (429, {'Retry-After': '0'}, 0)]
    profile = KeyServerProfile('Server', flaky, 'token', retry=RetryPolicy(**vars(FAST)))
    assert profile.compute_key(1, b'\x01') == b'\xab\xcd'
    assert len(Flaky.requests) == 3 and profile.state == 'closed'
    Flaky.script = [(503, {}, 0)] * 3
    with pytest.raises(KeyServerUnavailable, match='busy: HTTP 503'):
        profile.compute_key(1, b'\x01')
    Flaky.script = [(403, {}, 0)]  # Refused: not retried, and the server counts as up
    with pytest.raises(SecurityProfileError, match='refused /uds/key: HTTP 403') as refused:
        profile.compute_key(1, b'\x01')
    assert not isinstance(refused.value, KeyServerUnavailable)


def test_timeout_and_circuit_breaker(flaky):
    Flaky.script = [(200, {}, 1.0)]
    breaker = CircuitBreaker(failures=2, open_for=60)
    profile = KeyServerProfile('Server', flaky, 'token', retry=RetryPolicy(timeout=0.2, retries=0), breaker=breaker)
    with pytest.raises(KeyServerUnavailable, match='cannot be reached'):
        profile.compute_key(1, b'\x01')
    Flaky.script = [(500, {}, 0)]
    with pytest.raises(KeyServerUnavailable):
        profile.compute_key(1, b'\x01')
    assert profile.state == 'open'
    asked = len(Flaky.requests)
    started = time.monotonic()
    with pytest.raises(KeyServerUnavailable, match='not asked again for 60 s'):
        profile.compute_key(1, b'\x01')
    assert len(Flaky.requests) == asked and time.monotonic() - started < 0.1  # Not even tried


async def test_forget_ends_waiting_requests(flaky):
    """A request waiting out a long Retry-After ends at forget(); nothing keeps working for the profile."""
    Flaky.script = [(503, {'Retry-After': '30'}, 0)] * 3
    profile = KeyServerProfile('Server', flaky, 'token', retry=RetryPolicy(retries=2, max_delay=30))
    future = profile.submit('compute_key', 1, b'\x01')
    assert await wait_until(lambda: len(Flaky.requests) == 1)
    profile.forget()
    with pytest.raises(KeyServerUnavailable, match='cancelled'):
        future.result(timeout=2)
    assert len(Flaky.requests) == 1 and not profile._pending
    Flaky.script = []
    assert profile.compute_key(1, b'\x01') == b'\xab\xcd'  # Usable again after forget


async def test_offload_runs_remote_functions_on_the_pool():
    threads = []

    @key_server_io.remote
    def remote(value):
        threads.append(threading.current_thread().name)
        return value * 2

    async def awaited(value):
        return value + 1

    assert await key_server_io.offload(remote, 4) == 8
    assert threads[0].startswith('key-server')
    assert await key_server_io.offload(lambda value: value, 3) == 3
    assert await key_server_io.offload(awaited, 1) == 2


def test_pool_shutdown():
    future = key_server_io.submit(lambda: 'done')
    assert future.result(timeout=2) == 'done'
    key_server_io.shutdown()
    assert key_server_io.submit(lambda: 'again').result(timeout=2) == 'again'  # A new pool


class Profile:
    def __init__(self, name, key=None, error=None):
        self.name, self._key, self._error = name, key, error

    def compute_key(self, level, seed):
        if self._error is not None:
            raise self._error
        return self._key


async def test_fallback_walks_all_profiles():
    registry = ProfileRegistry()
    registry.add(LoadedProfile(Profile('Empty'), 'a'))
    registry.add(LoadedProfile(Profile('Broken', error=SecurityProfileError('bad licence')), 'b'))
    registry.add(LoadedProfile(Profile('Down', error=KeyServerUnavailable('timed out')), 'c'))
    registry.add(LoadedProfile(Profile('Keys', b'\x42'), 'd'))
    assert registry.answer('compute_key', 1, b'\x00') == b'\x42'
    assert await asyncio.wrap_future(registry.submit('compute_key', 1, b'\x00')) == b'\x42'
    registry.remove('Keys')
    with pytest.raises(NoAnswer) as no_answer:
        registry.answer('compute_key', 1, b'\x00')
    assert str(no_answer.value) == (
        'No security profile answered compute_key: Empty: no answer; Broken: error (bad licence); '
        'Down: unavailable (timed out)'
    )
    assert not no_answer.value.unanswered
    with pytest.raises(NoAnswer, match='No security profile offers sign'):
        registry.answer('sign', b'', 'ed25519')
    # 'profile:*' asks them in turn: None only when every profile simply had no answer
    registry.remove('Broken')
    registry.remove('Down')
    assert AnyProfile(registry).compute_key(1, b'\x00') is None
    assert registry.get('*').name == '*'


async def test_registry_cancels_pending_work():
    registry = ProfileRegistry()
    gate = threading.Event()

    class Slow:
        name = 'Slow'

        def prefetch(self):
            gate.wait(2)

        def forget(self):
            gate.set()

    registry.add(LoadedProfile(Slow(), 'x'))
    futures = registry.prefetch()
    assert len(futures) == 1
    registry.cancel_pending()
    assert gate.is_set()  # A running prefetch is told to stop; a queued one is cancelled
    assert await wait_until(futures[0].done)
    assert await wait_until(lambda: registry.pending == 0)
