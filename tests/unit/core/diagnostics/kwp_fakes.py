"""Fake KWP2000 modules for tests: one behind ISO-TP identifiers and one on a K-Line (pseudo-CAN frames as the
`elm327_kline` and `kline_raw` interfaces deliver them). Each answers with `handler(request) -> response bytes or
None` (None: no answer)."""

import asyncio

import can

from can_explorer.core.diagnostics.isotp_client import IsoTpClient


def default_handler(request: bytes):
    request = bytes(request)
    if request == b'\x3e':
        return b'\x7e'
    if request[:1] == b'\x10':
        return b'\x50' + request[1:2]
    if request[:2] == b'\x1a\x9b':
        return b'\x5a\x9b' + b'4B0907551K  ENGINE'
    if request == b'\x21\x01':
        return b'\x61\x01\x01\xc8\x18'
    return b'\x7f' + request[:1] + b'\x11'


class IsoTpModule:
    """A module answering on ISO-TP: requests on `request_id`, answers on `response_id`."""

    def __init__(self, session, request_id, response_id, handler=default_handler, extended=False):
        self.handler = handler
        self.requests = []
        self.endpoint = IsoTpClient(session, response_id, request_id, extended=extended)
        self._task = asyncio.get_running_loop().create_task(self._serve())

    async def _serve(self):
        while True:
            request = await self.endpoint.receive(None)
            self.requests.append(bytes(request))
            answer = self.handler(bytes(request))
            if answer is not None:
                await self.endpoint.send(answer)

    def close(self):
        self._task.cancel()
        self.endpoint.close()


class KLineModule:
    """A module on a K-Line at `address`, answering the tester `tester` with physical-addressing frames."""

    def __init__(self, session, address, handler=default_handler, tester=0xF1):
        self.session, self.address, self.tester, self.handler = session, address, tester, handler
        self.requests = []
        session.add_message_listener(self._on_message)

    def _on_message(self, msg: can.Message):
        if not msg.is_rx or not msg.is_extended_id or not msg.data:
            return
        if (msg.arbitration_id >> 8) & 0xFF != self.address or msg.arbitration_id & 0xFF != self.tester:
            return
        self.requests.append(bytes(msg.data))
        answer = self.handler(bytes(msg.data))
        if answer is not None:
            header = ((0x80 | len(answer)) << 16) | (self.tester << 8) | self.address
            self.session.send(
                can.Message(arbitration_id=header, is_extended_id=True, is_fd=len(answer) > 8, data=answer)
            )

    def close(self):
        self.session.remove_message_listener(self._on_message)


def kw1281_answers(title: int, data: bytes):
    """A cluster-like KW1281 module: identification (more on the first round), group 1, two fault codes, clear,
    login with code 12345; anything else NAK. A list of (title, data) blocks; [] answers ACK only."""
    from can_explorer.core.protocols import kw1281 as k

    if title == k.READ_IDENT:
        return [(k.ASCII_DATA, b'1J0920905L  '), (k.ASCII_DATA, b'KOMBI'), (k.ASCII_DATA, bytes.fromhex('000321869F'))]
    if title == k.GROUP_READ and data == b'\x01':
        return [(k.GROUP_RESPONSE, bytes.fromhex('01C818 1A324B'.replace(' ', '')))]
    if title == k.GROUP_READ and data == b'\x02':
        return []  # A group without values
    if title == k.READ_FAULTS:
        return [(k.FAULT_CODES, bytes.fromhex('01F423')), (k.FAULT_CODES, bytes.fromhex('0280A3'))]
    if title == k.CLEAR_FAULTS:
        return []
    if title == k.LOGIN:
        return [] if data[:2] == (12345).to_bytes(2, 'big') else [(k.NAK, b'')]
    return [(k.NAK, b'')]


class Kw1281Module:
    """A KW1281 module as the `kline_raw` interface presents it: its blocks as frames (0x12810000 | address); the
    identification after the first request (wake-up flagged), then the answer blocks and the closing ACK/NAK."""

    def __init__(self, session, address, answers=kw1281_answers):
        self.session, self.address, self.answers = session, address, answers
        self.requests = []
        self.woken = False
        session.add_message_listener(self._on_message)

    def _post(self, title, data, wakeup=False):
        from can_explorer.core.protocols.kw1281 import frame_id

        payload = bytes([title]) + bytes(data)
        self.session.send(
            can.Message(
                arbitration_id=frame_id(self.address, wakeup), is_extended_id=True, is_fd=len(payload) > 8,
                data=payload,
            )
        )  # fmt: skip

    def _on_message(self, msg: can.Message):
        from can_explorer.core.protocols import kw1281 as k

        if not msg.is_rx or not k.is_kw1281_frame(msg) or k.frame_address(msg) != self.address:
            return
        title, data = msg.data[0], bytes(msg.data[1:])
        self.requests.append((title, data))
        if title == k.END:
            self.woken = False
            return
        if not self.woken:
            self.woken = True
            for block in self.answers(k.READ_IDENT, b''):
                self._post(*block, wakeup=True)
        blocks = self.answers(title, data)
        for block in blocks:
            self._post(*block)
        if not blocks or blocks[-1][0] != k.NAK:
            self._post(k.ACK, b'')

    def close(self):
        self.session.remove_message_listener(self._on_message)
