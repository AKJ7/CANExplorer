from typing import Callable, Dict, Optional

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

PROTOCOL_DECODERS: Dict[str, Optional[Callable[[], ProtocolDecoder]]] = {
    'Raw': None,
    IsoTpDecoder.name: IsoTpDecoder,
    UdsDecoder.name: UdsDecoder,
    Kwp2000Decoder.name: Kwp2000Decoder,
    IsoTpExtendedDecoder.name: IsoTpExtendedDecoder,
    UdsExtendedDecoder.name: UdsExtendedDecoder,
    Kwp2000ExtendedDecoder.name: Kwp2000ExtendedDecoder,
    KLineDecoder.name: KLineDecoder,
    Tp20Decoder.name: Tp20Decoder,
    Kw1281Decoder.name: Kw1281Decoder,
    BapDecoder.name: BapDecoder,
    J1939Decoder.name: J1939Decoder,
    J1939_22Decoder.name: J1939_22Decoder,
    NmeaDecoder.name: NmeaDecoder,
    RvcDecoder.name: RvcDecoder,
    IsobusDecoder.name: IsobusDecoder,
    CanOpenDecoder.name: CanOpenDecoder,
    LinDecoder.name: LinDecoder,
    J1587Decoder.name: J1587Decoder,
    NmDecoder.name: NmDecoder,
    SecOcDecoder.name: SecOcDecoder,
    XcpDecoder.name: XcpDecoder,
    CcpDecoder.name: CcpDecoder,
}


def create_protocol_decoder(name: str) -> Optional[ProtocolDecoder]:
    try:
        factory = PROTOCOL_DECODERS[name]
    except KeyError:
        raise ValueError(f'Unknown protocol: {name!r}. Known: {", ".join(PROTOCOL_DECODERS)}') from None
    return factory() if factory is not None else None
