"""Where a KWP2000 module is reached: one description (`KwpLink`) for the three transports a KWP2000 module can sit
behind, and the channel (`KwpChannel`) that opens it for a `KwpClient`:

- `tp20` — VW TP 2.0 on CAN (`core/diagnostics/tp20.py`): the module's logical address; the channel setup finds its
  CAN identifiers. VW-group modules, roughly 2000–2011.
- `isotp` — KWP2000 on CAN over ISO-TP (ISO 14230-3 services over ISO 15765-2): a request and a response identifier,
  with an optional address byte for extended or mixed addressing (`6F1:12`), 29-bit identifiers when either is
  above 7FF. Mercedes, BMW, Volvo, PSA, Renault, Fiat, Toyota and others of the same era.
- `kline` — KWP2000 on K-Line (ISO 14230), through the `elm327_kline` or `kline_raw` interface: the module's target
  address and the tester's source address (F1).
- `kw1281` — VW KW1281 on K-Line, through the `kline_raw` interface in KW1281 mode: the module's address (00-7F).
  Not KWP2000 but its predecessor; its client (`core/diagnostics/kw1281.py`) offers the same methods where they
  make sense.

The page, the MCP tools and the scan build their clients from a `KwpLink`, so a module is described the same way
whichever transport it uses — including in a label file's module entry (`core/diagnostics/diagnostic_labels.py`):

    "modules": {"10": {"name": "Engine", "transport": {"kind": "isotp", "request": "7E0", "response": "7E8"}}}

Nothing about which module uses which transport or identifiers is built in: it comes from the user or the label file.
"""

from dataclasses import dataclass, replace
from typing import Any, Dict, Mapping, Optional

from can_explorer.core.bus.session import BusSession
from can_explorer.core.diagnostics.isotp_client import IsoTpClient, format_isotp_address, parse_isotp_address
from can_explorer.core.diagnostics.kwp2000_client import TESTER_ADDRESS, KLineTransport, KwpClient
from can_explorer.core.diagnostics.tp20 import Tp20Client

TRANSPORTS = ('tp20', 'isotp', 'kline', 'kw1281')
TRANSPORT_NAMES = {'tp20': 'VW TP 2.0', 'isotp': 'KWP2000 on ISO-TP', 'kline': 'K-Line', 'kw1281': 'VW KW1281 (K-Line)'}
_ALIASES = {
    'tp20': 'tp20',
    'tp2': 'tp20',
    'vwtp20': 'tp20',
    'isotp': 'isotp',
    'iso15765': 'isotp',
    'kline': 'kline',
    'iso14230': 'kline',
    'kw1281': 'kw1281',
    'kwp1281': 'kw1281',
}
ISOTP_MAX_STANDARD = 0x7FF


class KwpLinkError(ValueError):
    pass


def parse_transport(text: Any) -> str:
    """The transport kind from its name: 'tp20' (also 'TP 2.0'), 'isotp' ('ISO-TP'), 'kline' ('K-Line') or 'kw1281'."""
    key = ''.join(ch for ch in str(text).strip().lower() if ch.isalnum())
    kind = _ALIASES.get(key)
    if kind is None:
        raise KwpLinkError(f'Unknown KWP2000 transport {text!r}; use one of {", ".join(TRANSPORTS)}')
    return kind


def _byte(value: Any, what: str) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        number = value
    else:
        text = str(value).strip().lower().removeprefix('0x')
        try:
            number = int(text, 16)
        except ValueError:
            raise KwpLinkError(f'The {what} is a hex byte, e.g. 01, not {value!r}') from None
    if not 0 <= number <= 0xFF:
        raise KwpLinkError(f'The {what} must be 00-FF, got 0x{number:X}')
    return number


def _isotp_id(value: Any, what: str) -> tuple[int, Optional[int], bool]:
    """(identifier, address byte, 29-bit) from '7E0', '18DA10F1', '6F1:12' or an integer."""
    if isinstance(value, int) and not isinstance(value, bool):
        if not 0 <= value <= 0x1FFFFFFF:
            raise KwpLinkError(f'The {what} identifier 0x{value:X} is out of range')
        return value, None, value > ISOTP_MAX_STANDARD
    text = str(value).strip()
    if not text:
        raise KwpLinkError(f'Enter the {what} identifier, e.g. 7E0')
    can_id = text.partition(':')[0].strip().lower().removeprefix('0x')
    try:
        extended = int(can_id, 16) > ISOTP_MAX_STANDARD or len(can_id) > 3
        identifier, address = parse_isotp_address(text.lower().removeprefix('0x'), extended)
    except ValueError as e:
        raise KwpLinkError(f'Invalid {what} identifier {value!r}: {e}') from None
    return identifier, address, extended


@dataclass(frozen=True, slots=True)
class KwpLink:
    """How to reach one KWP2000 module. `address` is the module's logical address (TP 2.0), its target address
    (K-Line), or — on ISO-TP — the label-file key it is known by (optional, None when unknown)."""

    kind: str
    address: Optional[int] = None
    request_id: Optional[int] = None  # ISO-TP: the tester transmits on it
    response_id: Optional[int] = None  # ISO-TP: the module transmits on it
    request_address: Optional[int] = None  # ISO-TP extended/mixed addressing byte of requests
    response_address: Optional[int] = None  # ...and of responses
    extended: bool = False  # ISO-TP: 29-bit identifiers
    source: int = TESTER_ADDRESS  # K-Line: the tester's address

    def __post_init__(self):
        if self.kind not in TRANSPORTS:
            raise KwpLinkError(f'Unknown KWP2000 transport {self.kind!r}')
        if self.kind == 'isotp':
            if self.request_id is None or self.response_id is None:
                raise KwpLinkError('KWP2000 on ISO-TP needs a request and a response identifier')
        elif self.address is None:
            raise KwpLinkError('Enter the module address, e.g. 01')

    @classmethod
    def tp20(cls, address: Any) -> 'KwpLink':
        return cls('tp20', _byte(address, 'module address'))

    @classmethod
    def kline(cls, target: Any, source: Any = TESTER_ADDRESS) -> 'KwpLink':
        return cls('kline', _byte(target, 'target address'), source=_byte(source, 'tester address'))

    @classmethod
    def kw1281(cls, address: Any) -> 'KwpLink':
        value = _byte(address, 'module address')
        if value > 0x7F:
            raise KwpLinkError(f'A KW1281 module address is 00-7F, got 0x{value:02X}')
        return cls('kw1281', value)

    @classmethod
    def isotp(cls, request: Any, response: Any, address: Optional[int] = None) -> 'KwpLink':
        request_id, request_address, request_extended = _isotp_id(request, 'request')
        response_id, response_address, response_extended = _isotp_id(response, 'response')
        return cls(
            'isotp',
            address,
            request_id,
            response_id,
            request_address,
            response_address,
            request_extended or response_extended,
        )

    @classmethod
    def build(cls, kind: Any, module: Any = '', request: Any = '', response: Any = '', source: Any = '') -> 'KwpLink':
        """A link from text fields as a form or a tool gives them; the fields a transport does not use are ignored."""
        kind = parse_transport(kind)
        if kind == 'tp20':
            if not str(module).strip():
                raise KwpLinkError('Enter the module address, e.g. 01')
            return cls.tp20(module)
        if kind == 'kline':
            if not str(module).strip():
                raise KwpLinkError('Enter the target address, e.g. 33')
            return cls.kline(module, source if str(source).strip() else TESTER_ADDRESS)
        if kind == 'kw1281':
            if not str(module).strip():
                raise KwpLinkError('Enter the module address, e.g. 01')
            return cls.kw1281(module)
        address = _byte(module, 'module address') if str(module).strip() else None
        return cls.isotp(request, response, address)

    @classmethod
    def from_label(cls, address: int, entry: Mapping[str, Any]) -> 'KwpLink':
        """A link from a label file module's "transport" object: {"kind": "isotp", "request": "7E0", "response":
        "7E8"}, {"kind": "kline", "target": "10", "source": "F1"} or {"kind": "tp20"} (the module key is the
        logical address)."""
        if not isinstance(entry, Mapping):
            raise KwpLinkError(f'Module {address:02X}: "transport" must be an object')
        kind = parse_transport(entry.get('kind', 'tp20'))
        if kind == 'tp20':
            return cls.tp20(address)
        if kind == 'kline':
            return cls.kline(entry.get('target', address), entry.get('source', TESTER_ADDRESS))
        if kind == 'kw1281':
            return cls.kw1281(address)
        return cls.isotp(entry.get('request', ''), entry.get('response', ''), address)

    def with_address(self, address: Optional[int]) -> 'KwpLink':
        return replace(self, address=address)

    @property
    def request_text(self) -> str:
        if self.request_id is None:
            return ''
        return format_isotp_address(self.request_id, self.request_address, self.extended)

    @property
    def response_text(self) -> str:
        if self.response_id is None:
            return ''
        return format_isotp_address(self.response_id, self.response_address, self.extended)

    def describe(self) -> str:
        if self.kind == 'tp20':
            return f'TP 2.0 module 0x{self.address:02X}'
        if self.kind == 'kline':
            return f'K-Line target 0x{self.address:02X} from 0x{self.source:02X}'
        if self.kind == 'kw1281':
            return f'KW1281 module 0x{self.address:02X}'
        return f'ISO-TP {self.request_text} → {self.response_text}'

    def as_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {'transport': self.kind}
        if self.address is not None:
            result['address'] = f'{self.address:02X}'
        if self.kind == 'isotp':
            result['request'] = self.request_text
            result['response'] = self.response_text
        if self.kind == 'kline':
            result['source'] = f'{self.source:02X}'
        return result


class KwpChannel:
    """An open connection to one module for a `KwpClient` (`client`): a TP 2.0 channel (opened by `open`, kept
    alive by its channel tests), an ISO-TP endpoint or a K-Line transport. `close()` is synchronous, so it can run
    in a `finally` under cancellation."""

    def __init__(
        self,
        session: BusSession,
        link: KwpLink,
        timeout: float = 1.0,
        setup_timeout: Optional[float] = None,
        first_timeout: Optional[float] = None,
    ):
        """`timeout` is the wait for an answer; `setup_timeout` the wait for a TP 2.0 channel setup (default
        `timeout`); `first_timeout` the wait for the first answer on K-Line (default: long enough for an
        initialisation)."""
        self.session, self.link = session, link
        self._timeout = timeout
        self._setup_timeout = setup_timeout
        self._first_timeout = first_timeout
        self.transport: Any = None
        self.client: Optional[KwpClient] = None
        self._closed = False

    async def open(self) -> 'KwpChannel':
        link = self.link
        if link.kind == 'tp20':
            options: Dict[str, Any] = {'timeout': self._timeout}
            if self._setup_timeout is not None:
                options.update(keep_alive=0, setup_timeout=self._setup_timeout)
            transport = Tp20Client(self.session, link.address, **options)
            await transport.open()
        elif link.kind == 'isotp':
            config = getattr(getattr(self.session, 'source', None), 'config', None)
            transport = IsoTpClient(
                self.session,
                link.request_id,
                link.response_id,
                extended=link.extended,
                fd=bool(getattr(config, 'fd', False)),
                timeout=self._timeout,
                tx_address=link.request_address,
                rx_address=link.response_address,
            )
        elif link.kind == 'kw1281':
            from can_explorer.core.diagnostics.kw1281 import Kw1281Client, Kw1281Transport

            transport = Kw1281Transport(self.session, link.address)
            options = {} if self._first_timeout is None else {'first_timeout': self._first_timeout}
            self.transport = transport
            self.client = Kw1281Client(transport, **options)
            return self
        else:
            options = {} if self._first_timeout is None else {'first_timeout': self._first_timeout}
            transport = KLineTransport(self.session, link.address, link.source, **options)
        self.transport = transport
        self.client = KwpClient(transport, timeout=self._timeout)
        return self

    @property
    def keeps_session(self) -> bool:
        """Whether the client needs a TesterPresent keep-alive: KW1281's link is kept alive by the interface."""
        return self.link.kind != 'kw1281'

    @property
    def is_open(self) -> bool:
        if self._closed or self.transport is None:
            return False
        if self.link.kind == 'tp20':
            return self.transport.is_open
        return True

    def describe(self) -> str:
        """What the channel runs on, for a status line."""
        if self.link.kind == 'tp20' and self.transport is not None:
            return (
                f'module 0x{self.link.address:02X}: tester on 0x{self.transport.tx_id:03X}, '
                f'module on 0x{self.transport.rx_id:03X}'
            )
        return self.link.describe()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.transport is not None:
            if self.link.kind == 'kw1281':
                self.transport.end()  # Lets the interface stop its keep-alive with this module
            self.transport.close()  # TP 2.0: sends the disconnect synchronously

    async def aclose(self) -> None:
        """Close, waiting briefly for a TP 2.0 module's own disconnect."""
        if not self._closed and self.link.kind == 'tp20' and self.transport is not None:
            self._closed = True
            await self.transport.disconnect()
            return
        self.close()


async def open_channel(
    session: BusSession,
    link: KwpLink,
    timeout: float = 1.0,
    setup_timeout: Optional[float] = None,
    first_timeout: Optional[float] = None,
) -> KwpChannel:
    """Open a channel to the module `link` describes (the TP 2.0 channel setup runs here)."""
    return await KwpChannel(session, link, timeout, setup_timeout, first_timeout).open()
