"""Breaking end-to-end protection on purpose: frames of E2E protected or SecOC secured PDUs that are first computed
correctly by the existing code (core/security/e2e_check.py, core/security/secoc_check.py) and then broken in exactly
one chosen way, so a test checks the one fault it means to.

E2E faults (AUTOSAR profiles 2, 5 and 22):

- `freeze_counter` — every frame carries the same alive counter (the first one), with a correct CRC over it;
- `skip_counter` — the counter jumps by `1 + skip` instead of 1, with correct CRCs;
- `wrong_crc` — the counter counts, the CRC is inverted (all bits of its first byte);
- `wrong_data_id` — the CRC is correct for a different Data ID (each Data ID with its lowest bit flipped).

SecOC faults:

- `repeat_freshness` — every frame uses the same freshness value (the first one) with a correct MAC over it;
- `corrupt_mac` — a fresh freshness value, every transmitted MAC bit inverted;
- `truncate_mac` — a correctly secured frame with its last byte (part of the MAC) cut off.

`every` applies the fault to every n-th frame only (0 or 1: every frame); the others are protected normally.

Qt-free: the restbus applies these to the messages it sends (RestbusSimulator.set_protection_fault).
"""

from dataclasses import dataclass, field
from typing import Optional, Tuple

from can_explorer.core.security.e2e_check import E2eConfig

E2E_FAULTS = ('freeze_counter', 'skip_counter', 'wrong_crc', 'wrong_data_id')
SECOC_FAULTS = ('repeat_freshness', 'corrupt_mac', 'truncate_mac')
FAULTS = E2E_FAULTS + SECOC_FAULTS


class ProtectionFaultError(ValueError):
    """A fault that cannot be applied, e.g. an E2E fault on a message without E2E."""


@dataclass
class ProtectionFault:
    kind: str
    skip: int = 1  # skip_counter: counter values left out each time
    every: int = 0  # Only every n-th frame (0 or 1: each)
    applied: int = 0
    _frames: int = field(default=0, repr=False)
    _frozen_counter: Optional[int] = field(default=None, repr=False)
    _frozen_freshness: Optional[int] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.kind not in FAULTS:
            raise ProtectionFaultError(f'Unknown protection fault {self.kind!r}; one of {", ".join(FAULTS)}')
        if self.skip < 1 or self.every < 0:
            raise ProtectionFaultError('skip is at least 1, every at least 0')

    @property
    def is_e2e(self) -> bool:
        return self.kind in E2E_FAULTS

    def due(self) -> bool:
        """Whether this frame gets the fault (counts the frame)."""
        self._frames += 1
        return self.every <= 1 or self._frames % self.every == 0

    def to_dict(self):
        return {'kind': self.kind, 'skip': self.skip, 'every': self.every}


def _wrong_data_ids(config: E2eConfig) -> E2eConfig:
    return E2eConfig(config.category, tuple(data_id ^ 0x01 for data_id in config.data_ids), config.length)


def e2e_frame(config: E2eConfig, data: bytes, counter: int, fault: ProtectionFault) -> Tuple[bytes, int]:
    """The frame for `data` with counter `counter` under `fault`, and the counter for the next frame."""
    if not fault.is_e2e:
        raise ProtectionFaultError(f'{fault.kind} is a SecOC fault')
    modulus = config.counter_modulus
    next_counter = (counter + 1) % modulus
    if not fault.due():
        return config.protect(data, counter), next_counter
    fault.applied += 1
    if fault.kind == 'freeze_counter':
        if fault._frozen_counter is None:
            fault._frozen_counter = counter
        return config.protect(data, fault._frozen_counter), next_counter
    if fault.kind == 'skip_counter':
        return config.protect(data, counter), (counter + 1 + fault.skip) % modulus
    if fault.kind == 'wrong_data_id':
        return _wrong_data_ids(config).protect(data, counter), next_counter
    frame = bytearray(config.protect(data, counter))  # wrong_crc
    frame[0] ^= 0xFF  # The (first) CRC byte: byte 0 in profiles 2, 5 and 22
    return bytes(frame), next_counter


def secoc_frame(verifier, config, payload: bytes, fault: ProtectionFault) -> bytes:
    """The secured frame of `payload` under `fault`; `verifier` is the connection's SecOcVerifier (with its keys)."""
    if fault.is_e2e:
        raise ProtectionFaultError(f'{fault.kind} is an E2E fault')
    if not fault.due():
        return verifier.secure(config, payload)
    fault.applied += 1
    if fault.kind == 'repeat_freshness':
        if fault._frozen_freshness is None:
            fault._frozen_freshness = verifier.freshness.next_value(config)
        return verifier.secure(config, payload, fault._frozen_freshness)
    frame = bytearray(verifier.secure(config, payload))
    if fault.kind == 'truncate_mac':
        return bytes(frame[:-1])
    start = (config.payload_length or 0) * 8 + (config.freshness_tx_bits or 0)  # corrupt_mac
    for bit in range(start, start + (config.auth_tx_bits or 0)):
        frame[bit // 8] ^= 0x80 >> (bit % 8)  # The trailer is big-endian: bit 0 is the top bit of its byte
    return bytes(frame)
