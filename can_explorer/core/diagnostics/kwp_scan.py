"""Scanning for KWP2000 modules on any transport (`core/diagnostics/kwp_transport.py`).

- **TP 2.0**: a channel setup to each logical address (`core/diagnostics/tp20_scan.py`).
- **ISO-TP**: each request/response identifier pair gets a TesterPresent (0x3E); any answer — positive or negative
  — means a module listens there. Pairs are given as ranges of request identifiers with a response offset
  (`7E0-7E7` with +8: 7E0/7E8 … 7E7/7EF) or as explicit pairs (`7E0/7E8, 6F1:12/612:F1`).
- **KW1281**: each address gets a wake-up and a ReadIdentification; the identification is always read (it is what
  the module sends first). About 3-6 s per address, nothing answers faster than the 2 s wake-up.
- **K-Line**: each target address gets a TesterPresent. On K-Line every new target means a fresh initialisation
  (done by the ELM327, or by the `kline_raw` backend: about 0.4 s with the fast and 2.5 s with the 5-baud init), so
  a K-Line scan is slow: scan the addresses you expect, not 00-FF.

A module that answers gets, if asked, a StartDiagnosticSession and a ReadECUIdentification with the option you give
(none is assumed). Nothing else is sent. Which identifiers or addresses hold which module is not built in: names
come from a label file, matched by address or — on ISO-TP — by the identifiers of its "transport" entry.
"""

from typing import AsyncIterator, Iterable, List, Optional

from can_explorer.core.bus.session import BusSession
from can_explorer.core.diagnostics.diagnostic_labels import LabelFile
from can_explorer.core.diagnostics.kwp2000_client import KwpError
from can_explorer.core.diagnostics.kwp_transport import KwpChannel, KwpLink, KwpLinkError, parse_transport
from can_explorer.core.diagnostics.tp20 import Tp20Error
from can_explorer.core.diagnostics.tp20_scan import SETUP_TIMEOUT, ModuleScanResult, parse_addresses, scan_modules

ISOTP_PROBE_TIMEOUT = 0.1  # A CAN module answers TesterPresent in milliseconds
KLINE_PROBE_TIMEOUT = 3.0  # Covers a 5-baud initialisation (about 2.5 s) before the answer
KW1281_PROBE_TIMEOUT = 6.0  # The wake-up (2 s) and the identification blocks, byte by byte
DEFAULT_RESPONSE_OFFSET = 8  # 7E0 -> 7E8, the common pairing (ISO 15765-4); not assumed for explicit pairs
MAX_PAIRS = 0x800
TESTER_PRESENT = b'\x3e'

DEFAULT_TARGETS = {'tp20': '01-FF', 'isotp': '7E0-7E7', 'kline': '33', 'kw1281': '01'}


def probe_timeout(kind: str) -> float:
    kind = parse_transport(kind)
    timeouts = {
        'tp20': SETUP_TIMEOUT,
        'isotp': ISOTP_PROBE_TIMEOUT,
        'kline': KLINE_PROBE_TIMEOUT,
        'kw1281': KW1281_PROBE_TIMEOUT,
    }
    return timeouts[kind]


def parse_isotp_pairs(text: str, offset: int = DEFAULT_RESPONSE_OFFSET) -> List[KwpLink]:
    """ISO-TP identifier pairs from '7E0-7E7' (request identifiers; response = request + `offset`), '7E0' (one) or
    '7E0/7E8' and '6F1:12/612:F1' (explicit pairs, with extended/mixed addressing bytes), separated by commas."""
    links: List[KwpLink] = []
    for part in str(text).replace(';', ',').split(','):
        part = part.strip()
        if not part:
            continue
        if '/' in part:
            request, _, response = part.partition('/')
            links.append(KwpLink.isotp(request.strip(), response.strip()))
            continue
        first, dash, last = part.partition('-')
        try:
            low = int(first.strip(), 16)
            high = int(last.strip(), 16) if dash else low
        except ValueError:
            raise KwpLinkError(
                f'Invalid identifier range {part!r}: use hex like 7E0-7E7, 7E0/7E8 or 6F1:12/612:F1'
            ) from None
        if not low <= high:
            raise KwpLinkError(f'Identifier range {part!r} must go from low to high')
        if high - low + 1 + len(links) > MAX_PAIRS:
            raise KwpLinkError(f'At most {MAX_PAIRS} identifier pairs a scan')
        width = 8 if max(high + offset, high) > 0x7FF or len(first.strip()) > 3 else 3
        for request in range(low, high + 1):
            response = request + offset
            if response < 0:
                raise KwpLinkError(f'The response offset {offset} gives a negative identifier for {request:X}')
            links.append(KwpLink.isotp(f'{request:0{width}X}', f'{response:0{width}X}'))
    if not links:
        raise KwpLinkError('No identifiers to scan')
    return links


def parse_targets(kind: str, text: str, offset: int = DEFAULT_RESPONSE_OFFSET) -> List[KwpLink]:
    """The links a scan of `kind` visits, from the targets text of the page or tool."""
    kind = parse_transport(kind)
    if kind == 'isotp':
        return parse_isotp_pairs(text, offset)
    addresses = parse_addresses(text)
    if kind == 'tp20':
        return [KwpLink.tp20(address) for address in addresses]
    if kind == 'kw1281':
        return [KwpLink.kw1281(address) for address in addresses]
    return [KwpLink.kline(address) for address in addresses]


async def scan_links(
    session: BusSession,
    links: Iterable[KwpLink],
    probe: Optional[float] = None,
    identification: Optional[int] = None,
    diagnostic_session: Optional[int] = None,
    labels: Optional[LabelFile] = None,
    timeout: float = 1.0,
) -> AsyncIterator[ModuleScanResult]:
    """Yield a result for every link (`found` False when nothing answered), in order. TP 2.0 links use the TP 2.0
    scan; ISO-TP and K-Line links get a TesterPresent with `probe` seconds to answer (default per transport)."""
    links = list(links)
    tp20 = [link for link in links if link.kind == 'tp20']
    if tp20:
        if len(tp20) != len(links):
            raise KwpLinkError('A scan covers one transport at a time')
        results = scan_modules(
            session,
            [link.address for link in tp20],
            SETUP_TIMEOUT if probe is None else probe,
            identification,
            diagnostic_session,
            labels,
            timeout,
        )
        async for result in results:
            yield result
        return
    for link in links:
        address = labels.module_for(link) if labels else link.address
        if address is None:
            address = link.address
        name = labels.module_name(address) if labels and address is not None else ''
        found_link = link.with_address(address) if link.kind == 'isotp' else link
        wait = probe_timeout(link.kind) if probe is None else probe
        channel = KwpChannel(session, link, timeout=wait, first_timeout=wait)
        try:
            await channel.open()
            if link.kind == 'kw1281':
                try:
                    ident = await channel.client.read_identification()
                except KwpError:
                    yield ModuleScanResult(address, False, name=name, link=found_link)
                    continue
                text = ident.describe().encode('ascii', 'replace')
                yield ModuleScanResult(address, True, name=name, identification=text, link=found_link)
                continue
            answer = await channel.client.request(TESTER_PRESENT)  # Never raises
            if answer.response is None:
                yield ModuleScanResult(address, False, name=name, link=found_link)
                continue
            data, error = None, ''
            if identification is not None:
                channel.client.timeout = timeout
                try:
                    if diagnostic_session is not None:
                        await channel.client.start_diagnostic_session(diagnostic_session)
                    data = await channel.client.read_ecu_identification(identification)
                except (KwpError, Tp20Error) as e:
                    error = str(e)
            yield ModuleScanResult(address, True, link.request_id, link.response_id, name, data, error, link=found_link)
        finally:
            channel.close()  # Synchronous: never await in a generator's finally (it runs under cancel)
