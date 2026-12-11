"""The passive protocol decoders, by name. Built-ins register here at import; plugins add theirs through
`PluginContext.add_decoder` (core/app/plugins.py). `PROTOCOL_DECODERS` is a live view of the registry: the GUI
protocol list, `create_protocol_decoder` and the MCP `decode_protocol` tool all read it."""

from typing import Callable, Optional

from can_explorer.core.app.registry import BUILTIN, LiveMapping, Registry

from can_explorer.core.databases.decoding import ProtocolDecoder
from can_explorer.core.protocols.bap import BapDecoder
from can_explorer.core.protocols.canopen import CanOpenDecoder
from can_explorer.core.protocols.isobus import IsobusDecoder
from can_explorer.core.protocols.isotp import IsoTpDecoder, IsoTpExtendedDecoder
from can_explorer.core.protocols.j1587 import J1587Decoder
from can_explorer.core.protocols.j1939 import J1939Decoder, J1939_22Decoder
from can_explorer.core.protocols.kline import KLineDecoder
from can_explorer.core.protocols.kw1281 import Kw1281Decoder
from can_explorer.core.protocols.kwp2000 import Kwp2000Decoder, Kwp2000ExtendedDecoder
from can_explorer.core.protocols.nm import NmDecoder
from can_explorer.core.protocols.nmea2000 import NmeaDecoder
from can_explorer.core.protocols.rvc import RvcDecoder
from can_explorer.core.protocols.tp20 import Tp20Decoder
from can_explorer.core.protocols.xcp import CcpDecoder, XcpDecoder
from can_explorer.core.lin.lin import LinDecoder
from can_explorer.core.security.secoc import SecOcDecoder
from can_explorer.core.diagnostics.uds import UdsDecoder, UdsExtendedDecoder

RAW = 'Raw'  # No protocol decoder

DECODERS: Registry[Optional[Callable[[], ProtocolDecoder]]] = Registry('protocol decoder')
DECODERS.add(RAW, None, BUILTIN)
for _factory in (
    IsoTpDecoder,
    UdsDecoder,
    Kwp2000Decoder,
    IsoTpExtendedDecoder,
    UdsExtendedDecoder,
    Kwp2000ExtendedDecoder,
    KLineDecoder,
    Tp20Decoder,
    Kw1281Decoder,
    BapDecoder,
    J1939Decoder,
    J1939_22Decoder,
    NmeaDecoder,
    RvcDecoder,
    IsobusDecoder,
    CanOpenDecoder,
    LinDecoder,
    J1587Decoder,
    NmDecoder,
    SecOcDecoder,
    XcpDecoder,
    CcpDecoder,
):
    DECODERS.add(_factory.name, _factory, BUILTIN)

# name -> factory (None for Raw), built-ins first, then plugin decoders
PROTOCOL_DECODERS: LiveMapping = LiveMapping(lambda: dict(DECODERS.items()))


def create_protocol_decoder(name: str) -> Optional[ProtocolDecoder]:
    try:
        factory = DECODERS[name]
    except KeyError:
        raise ValueError(f'Unknown protocol: {name!r}. Known: {", ".join(PROTOCOL_DECODERS)}') from None
    return factory() if factory is not None else None
