"""Diagnostic requests for plugins (plugin API 1.1): `ctx.diagnostics`, the one way a plugin sends anything.

A plugin gets clients over the **user's active connection**, never a bus of its own, so its requests show in the
trace like any other diagnostic request:

    async with ctx.diagnostics.uds(request=0x714, response=0x77E) as uds:      # UdsClient over ISO-TP
        vin = await uds.read_data_by_identifier(0xF190)

    async with ctx.diagnostics.kwp(KwpLink.tp20(0x09)) as kwp:                # KwpClient over VW TP 2.0
        ident = await kwp.read_identification(0x9B)

Rules:

- **Availability.** `available` is False without a connection, while it is closed, and on a connection that cannot
  transmit (a replayed log); `unavailable_reason` says which. Opening a client then raises `DiagnosticsUnavailable`.
- **Consent.** The first request of a plugin asks the host (`DiagnosticsHost.ask`): the application asks the user
  once ("<plugin> wants to send diagnostic requests on can0") and remembers the answer per plugin in plugins.json,
  like *Expose to MCP*; the `can-mcp` server grants it when it was started with a diagnostics tier. A refusal
  raises `DiagnosticsRefused`.
- **Exclusive use.** Two users of one ISO-TP pair or one TP 2.0 channel break each other. `TRANSPORT_LOCKS` holds a
  claim per transport address and session; the built-in pages claim theirs too, so a plugin that cannot get one
  gets `TransportInUse` naming the user ("in use by the TP 2.0 page").
- **Withdraw.** Disabling a plugin closes its open channels (a TP 2.0 disconnect, keep-alives stopped).

This module is Qt-free: the GUI and `can-mcp` each install a `DiagnosticsHost` on the plugin manager.
"""

import asyncio
import inspect
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, Hashable, List, Optional, Tuple, Union

logger = logging.getLogger(__name__)

# The MCP permission tiers a plugin tool can ask for ('' = read-only: offered whenever its plugin is exposed)
MCP_TIERS = ('', 'diagnostics', 'control', 'send')


class DiagnosticsError(Exception):
    """Why a plugin's diagnostic request could not be made (the base of the errors below)."""


class DiagnosticsUnavailable(DiagnosticsError):
    pass


class DiagnosticsRefused(DiagnosticsError):
    pass


class TransportInUse(DiagnosticsError):
    pass


def tier_allowed(tier: str, can_diagnose: bool, can_control: bool, can_send: bool) -> bool:
    """Whether an MCP tool of `tier` is offered by a server with these permissions (a higher tier grants the lower)."""
    return {'': True, 'diagnostics': can_diagnose, 'control': can_control, 'send': can_send}.get(tier, False)


# --- Claims on transport addresses ---


class TransportLocks:
    """Who uses which transport address on which bus session. A claim is (session, key) -> owner; keys come from
    `isotp_key`, `kwp_key`. Claims are not re-entrant: a second claim by the same owner is refused as well, since two
    clients of one address break each other whoever made them."""

    def __init__(self):
        self._owners: Dict[Tuple[int, Hashable], str] = {}

    def owner(self, session: Any, key: Hashable) -> str:
        """Who holds the address now, or ''."""
        return self._owners.get((id(session), key), '')

    def claim(self, session: Any, key: Hashable, owner: str, what: str = '') -> Callable[[], None]:
        """Claim the address for `owner`; returns the function that releases it. Raises TransportInUse."""
        slot = (id(session), key)
        holder = self._owners.get(slot)
        if holder is not None:
            raise TransportInUse(f'{what or describe_key(key)} is in use by {holder}')
        self._owners[slot] = owner

        def release() -> None:
            if self._owners.get(slot) == owner:
                del self._owners[slot]

        return release

    def clear(self) -> None:
        self._owners.clear()


def isotp_key(request_id: int, response_id: int, request_address: Optional[int] = None, **_ignored) -> Hashable:
    """The claim key of an ISO-TP pair: whoever receives on `response_id` (with that address byte) owns it."""
    return ('isotp', int(response_id), request_address, int(request_id))


def kwp_key(link: Any) -> Hashable:
    """The claim key of a KWP2000 link (core/diagnostics/kwp_transport.py:KwpLink)."""
    if link.kind == 'isotp':
        return isotp_key(link.request_id, link.response_id, link.request_address)
    return (link.kind, link.address)


def describe_key(key: Hashable) -> str:
    if isinstance(key, tuple) and key and key[0] == 'isotp':
        return f'ISO-TP 0x{key[3]:X} → 0x{key[1]:X}'
    if isinstance(key, tuple) and len(key) == 2 and key[0] == 'tp20':
        return f'TP 2.0 module 0x{key[1]:02X}'
    if isinstance(key, tuple) and len(key) == 2:
        return f'{key[0]} module 0x{key[1]:02X}'
    return str(key)


TRANSPORT_LOCKS = TransportLocks()  # Process-wide: plugins and the built-in pages claim here


# --- What the application provides ---

Consent = Union[bool, Awaitable[bool]]


@dataclass
class DiagnosticsHost:
    """What the host application gives plugin diagnostics: `session()` the active bus session (or None), `name()` a
    short name of the connection for messages ('can0'), and `ask(plugin, where)` whether that plugin may send
    diagnostic requests (True/False, or an awaitable of it). Without `ask`, only plugins the user already allowed in
    the Plugins dialog may send."""

    session: Callable[[], Any] = lambda: None
    name: Callable[[], str] = lambda: ''
    ask: Optional[Callable[[str, str], Consent]] = None


NO_HOST = DiagnosticsHost()


def connection_name(session: Any) -> str:
    """A short name of a session's connection: its channel ('can0'), else its source's description."""
    source = getattr(session, 'source', None)
    config = getattr(source, 'config', None)
    channel = getattr(config, 'channel', None)
    if channel:
        return str(channel)
    return str(getattr(source, 'description', '') or 'the connection')


# --- The access object ---


class _Open:
    """One open client of a plugin: its claim and how to close it."""

    def __init__(self, release: Callable[[], None], close: Callable[[], None], description: str):
        self.release, self._close, self.description = release, close, description
        self.closed = False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self._close()
        except Exception as e:  # noqa: BLE001 - closing must not raise
            logger.debug(f'Closing {self.description}: {e}')
        finally:
            self.release()


class DiagnosticsAccess:
    """`ctx.diagnostics` of one plugin. `allowed()` and `remember(bool)` read and keep the user's consent;
    `host()` returns the current DiagnosticsHost. One object per plugin, kept across register/unregister."""

    def __init__(
        self,
        plugin: str,
        host: Callable[[], DiagnosticsHost],
        allowed: Callable[[], bool] = lambda: False,
        locks: Optional[TransportLocks] = None,
    ):
        self.plugin = plugin
        self._host = host
        self._allowed = allowed
        self._locks = locks if locks is not None else TRANSPORT_LOCKS
        self._open: List[_Open] = []

    # State

    @property
    def session(self) -> Any:
        """The bus session requests go to (the user's active connection), or None."""
        try:
            return self._host().session()
        except Exception as e:  # noqa: BLE001 - a broken host means no session, not a crash
            logger.debug(f'Diagnostics host failed: {e}')
            return None

    @property
    def unavailable_reason(self) -> str:
        """Why no request can be sent now, or ''."""
        session = self.session
        if session is None:
            return 'No connection: connect to a bus first'
        if not getattr(session, 'is_open', False):
            return 'The connection is not open'
        if not getattr(getattr(session, 'source', None), 'can_send', False):
            return 'The connection cannot transmit (a replayed log or a listen-only interface)'
        return ''

    @property
    def available(self) -> bool:
        return not self.unavailable_reason

    @property
    def connection(self) -> str:
        """The name of the connection requests go to ('can0'), or ''."""
        session = self.session
        if session is None:
            return ''
        try:
            return self._host().name() or connection_name(session)
        except Exception:  # noqa: BLE001
            return connection_name(session)

    @property
    def open_count(self) -> int:
        return sum(1 for item in self._open if not item.closed)

    # Clients

    @asynccontextmanager
    async def uds(
        self,
        request: int,
        response: int,
        *,
        extended: Optional[bool] = None,
        request_address: Optional[int] = None,
        response_address: Optional[int] = None,
        timeout: float = 1.0,
        keep_alive: bool = False,
    ) -> AsyncIterator[Any]:
        """A UdsClient (core/diagnostics/uds.py) over ISO-TP on the active connection: requests on `request`, answers
        on `response` (29-bit identifiers when either is above 0x7FF, or with `extended`), with the address bytes of
        extended or mixed addressing when given. `keep_alive` sends TesterPresent while the block runs (for a
        non-default session). Closed, and its address released, when the block ends."""
        from can_explorer.core.diagnostics.isotp_client import IsoTpClient
        from can_explorer.core.diagnostics.uds import SessionKeepAlive, UdsClient

        request, response = int(request), int(response)
        extended = bool(extended) if extended is not None else max(request, response) > 0x7FF
        session = await self._session()
        release = self._locks.claim(
            session,
            isotp_key(request, response, request_address),
            self._owner(),
            f'ISO-TP 0x{request:X} → 0x{response:X}',
        )
        transport = None
        alive = None
        try:
            config = getattr(session.source, 'config', None)
            transport = IsoTpClient(
                session,
                request,
                response,
                extended=extended,
                fd=bool(getattr(config, 'fd', False)),
                timeout=timeout,
                tx_address=request_address,
                rx_address=response_address,
            )
            client = UdsClient(transport, timeout=timeout)
            if keep_alive:
                alive = SessionKeepAlive(transport)
                alive.start()

            def close() -> None:
                if alive is not None:
                    alive.stop()
                transport.close()

            item = self._track(release, close, f'ISO-TP 0x{request:X} → 0x{response:X}')
        except BaseException:
            if alive is not None:
                alive.stop()
            if transport is not None:
                transport.close()
            release()
            raise
        try:
            yield client
        finally:
            item.close()
            self._forget(item)

    @asynccontextmanager
    async def kwp(
        self,
        link: Any,
        *,
        timeout: float = 1.0,
        setup_timeout: Optional[float] = None,
        keep_alive: bool = False,
    ) -> AsyncIterator[Any]:
        """A KwpClient (core/diagnostics/kwp2000_client.py) over the transport a KwpLink describes (VW TP 2.0, ISO-TP,
        K-Line; KW1281 gives a Kw1281Client), on the active connection. The TP 2.0 channel is set up here and
        disconnected when the block ends. `keep_alive` sends KWP TesterPresent between requests (not on KW1281)."""
        from can_explorer.core.diagnostics.kwp2000_client import KwpKeepAlive
        from can_explorer.core.diagnostics.kwp_transport import KwpChannel

        session = await self._session()
        release = self._locks.claim(session, kwp_key(link), self._owner(), link.describe())
        channel = KwpChannel(session, link, timeout=timeout, setup_timeout=setup_timeout)
        alive = None
        try:
            await channel.open()
            if keep_alive and channel.keeps_session:
                alive = KwpKeepAlive(channel.client)
                alive.start()

            def close() -> None:
                if alive is not None:
                    alive.stop()
                channel.close()

            item = self._track(release, close, link.describe())
        except BaseException:
            if alive is not None:
                alive.stop()
            channel.close()
            release()
            raise
        try:
            yield channel.client
        finally:
            if alive is not None:
                alive.stop()
            if not item.closed:
                try:
                    await channel.aclose()  # Waits briefly for a TP 2.0 module's own disconnect
                except Exception as e:  # noqa: BLE001
                    logger.debug(f'Closing {link.describe()}: {e}')
            item.close()
            self._forget(item)

    def close(self) -> None:
        """Close every open client of the plugin (when it is disabled): TP 2.0 channels are disconnected, keep-alives
        stopped, addresses released. A block still running gets errors from its closed client."""
        for item in list(self._open):
            item.close()
        self._open.clear()

    # Internals

    def _owner(self) -> str:
        return f'plugin {self.plugin}'

    def _track(self, release: Callable[[], None], close: Callable[[], None], description: str) -> _Open:
        item = _Open(release, close, description)
        self._open.append(item)
        return item

    def _forget(self, item: _Open) -> None:
        if item in self._open:
            self._open.remove(item)

    async def _session(self) -> Any:
        reason = self.unavailable_reason
        if reason:
            raise DiagnosticsUnavailable(reason)
        session = self.session
        if not self._allowed():
            host = self._host()
            if host.ask is None:
                raise DiagnosticsRefused(
                    f'Plugin {self.plugin} may not send diagnostic requests: allow it in the Plugins dialog'
                )
            answer = host.ask(self.plugin, self.connection)
            if inspect.isawaitable(answer):
                answer = await answer
            if not answer:
                raise DiagnosticsRefused(f'Sending diagnostic requests was not allowed for plugin {self.plugin}')
        if self.session is not session:  # The user switched connections while being asked
            raise DiagnosticsUnavailable('The connection changed; try again')
        return session


async def wait_closed(access: DiagnosticsAccess, timeout: float = 1.0) -> bool:
    """Wait until the plugin has no open clients (tests and the withdraw path); True when none are left."""
    deadline = asyncio.get_running_loop().time() + timeout
    while access.open_count:
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True
