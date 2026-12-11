"""Passive ISOBUS (ISO 11783) decoder: the agricultural and forestry network built on SAE J1939 (29-bit identifiers
at 250 kbit/s, address claim, transport protocols).

ISO 11783 is not public. Everything decoded here follows AgIsoStack++ (github.com/Open-Agriculture/AgIsoStack-plus
-plus, MIT), which implements it: the parameter group numbers (can_general_parameter_group_numbers.hpp), the Virtual
Terminal function codes and the fields its client reads (isobus_virtual_terminal_base.hpp, _client.cpp), the Task
Controller process data commands (isobus_task_controller_client.hpp/.cpp), the speed and distance messages,
guidance, language command, time and date, maintain power and heartbeat (their isobus_*.cpp), and the NAME device
classes (can_NAME.hpp). DDIs are named with the data dictionary AgIsoStack++ generates from the public ISOBUS Data
Dictionary (resources/protocols/isobus_ddis.json, tools/generate_isobus.py).

What AgIsoStack++ does not cover is labelled, not expanded: VT commands are named with the object they address,
not every parameter; file server, sequence control, the ISOBUS shortcut button and proprietary messages are named
only; function codes from 128 on depend on industry group and device class and are shown as numbers.

Object pools: a VT object pool (object pool transfer messages, over TP/ETP) and a DDOP (TC device descriptor
object pool transfer) are reassembled per sender and kept in `pools` once complete, bounded in size and number;
core/networks/isobus_objects.py parses them.
"""

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import can

from can_explorer.core.protocols.j1939 import J1939Decoder, default_pgn_label

DDI_TABLE = Path(__file__).resolve().parent.parent.parent / 'resources' / 'protocols' / 'isobus_ddis.json'

PGN_GUIDANCE_MACHINE_INFO = 0xAC00
PGN_GUIDANCE_SYSTEM_COMMAND = 0xAD00
PGN_PROCESS_DATA = 0xCB00
PGN_VT_TO_ECU = 0xE600
PGN_ECU_TO_VT = 0xE700
PGN_MACHINE_SELECTED_SPEED = 0xF022
PGN_HEARTBEAT = 0xF0E4
PGN_WORKING_SET_MEMBER = 0xFE0C
PGN_WORKING_SET_MASTER = 0xFE0D
PGN_LANGUAGE_COMMAND = 0xFE0F
PGN_MAINTAIN_POWER = 0xFE47
PGN_WHEEL_BASED_SPEED = 0xFE48
PGN_GROUND_BASED_SPEED = 0xFE49
PGN_MACHINE_SELECTED_SPEED_COMMAND = 0xFD43
PGN_TIME_DATE = 0xFEE6

ISOBUS_PGN_NAMES = {
    PGN_GUIDANCE_MACHINE_INFO: 'Guidance Machine Info',
    PGN_GUIDANCE_SYSTEM_COMMAND: 'Guidance System Command',
    0xC300: 'DM22',
    PGN_PROCESS_DATA: 'Process Data',
    0xCC00: 'Request for Repetition Rate',
    0xDF00: 'DM13',
    0xD900: 'DM14',
    0xD800: 'DM15',
    0xD700: 'DM16',
    PGN_VT_TO_ECU: 'VT to ECU',
    PGN_ECU_TO_VT: 'ECU to VT',
    0xEF00: 'Proprietary A',
    PGN_MACHINE_SELECTED_SPEED: 'Machine Selected Speed',
    PGN_HEARTBEAT: 'Heartbeat',
    0xFC8D: 'Product Identification',
    0xFC8E: 'Control Function Functionalities',
    0xFD02: 'All Implements Stop Operations Switch State',
    0xFD32: 'Diagnostic Protocol Identification',
    0xFD42: 'ISOBUS Compliance Certification',
    PGN_MACHINE_SELECTED_SPEED_COMMAND: 'Machine Selected Speed Command',
    0xFDC5: 'ECU Identification Information',
    PGN_WORKING_SET_MEMBER: 'Working Set Member',
    PGN_WORKING_SET_MASTER: 'Working Set Master',
    0xFE0E: 'Response for Repetition Rate',
    PGN_LANGUAGE_COMMAND: 'Language Command',
    PGN_MAINTAIN_POWER: 'Maintain Power',
    PGN_WHEEL_BASED_SPEED: 'Wheel-Based Speed and Distance',
    PGN_GROUND_BASED_SPEED: 'Ground-Based Speed and Distance',
    0xFECC: 'DM3',
    0xFED3: 'DM11',
    PGN_TIME_DATE: 'Time/Date',
}

VT_FUNCTIONS = {
    0x00: 'Soft Key Activation',
    0x01: 'Button Activation',
    0x02: 'Pointing Event',
    0x03: 'VT Select Input Object',
    0x04: 'VT ESC',
    0x05: 'VT Change Numeric Value',
    0x06: 'VT Change Active Mask',
    0x07: 'VT Change Soft Key Mask',
    0x08: 'VT Change String Value',
    0x09: 'VT On User-Layout Hide/Show',
    0x0A: 'VT Control Audio Signal Termination',
    0x11: 'Object Pool Transfer',
    0x12: 'End of Object Pool',
    0x20: 'Auxiliary Assignment Type 1',
    0x21: 'Auxiliary Input Type 1 Status',
    0x22: 'Preferred Assignment',
    0x23: 'Auxiliary Input Type 2 Maintenance',
    0x24: 'Auxiliary Assignment Type 2',
    0x25: 'Auxiliary Input Status Type 2 Enable',
    0x26: 'Auxiliary Input Type 2 Status',
    0x27: 'Auxiliary Capabilities',
    0x90: 'Select Active Working Set',
    0x92: 'ESC',
    0xA0: 'Hide/Show Object',
    0xA1: 'Enable/Disable Object',
    0xA2: 'Select Input Object',
    0xA3: 'Control Audio Signal',
    0xA4: 'Set Audio Volume',
    0xA5: 'Change Child Location',
    0xA6: 'Change Size',
    0xA7: 'Change Background Colour',
    0xA8: 'Change Numeric Value',
    0xA9: 'Change End Point',
    0xAA: 'Change Font Attributes',
    0xAB: 'Change Line Attributes',
    0xAC: 'Change Fill Attributes',
    0xAD: 'Change Active Mask',
    0xAE: 'Change Soft Key Mask',
    0xAF: 'Change Attribute',
    0xB0: 'Change Priority',
    0xB1: 'Change List Item',
    0xB2: 'Delete Object Pool',
    0xB3: 'Change String Value',
    0xB4: 'Change Child Position',
    0xB5: 'Change Object Label',
    0xB6: 'Change Polygon Point',
    0xB7: 'Change Polygon Scale',
    0xB8: 'Graphics Context',
    0xB9: 'Get Attribute Value',
    0xBA: 'Select Colour Map',
    0xBB: 'Identify VT',
    0xBC: 'Execute Extended Macro',
    0xBD: 'Lock/Unlock Mask',
    0xBE: 'Execute Macro',
    0xC0: 'Get Memory',
    0xC1: 'Get Supported Widechars',
    0xC2: 'Get Number of Soft Keys',
    0xC3: 'Get Text Font Data',
    0xC4: 'Get Window Mask Data',
    0xC5: 'Get Supported Objects',
    0xC6: 'Screen Capture',
    0xC7: 'Get Hardware',
    0xD0: 'Store Version',
    0xD1: 'Load Version',
    0xD2: 'Delete Version',
    0xD3: 'Extended Get Versions',
    0xD4: 'Extended Store Version',
    0xD5: 'Extended Load Version',
    0xD6: 'Extended Delete Version',
    0xDF: 'Get Versions',
    0xE0: 'Get Versions Response',
    0xFD: 'Unsupported VT Function',
    0xFE: 'VT Status',
    0xFF: 'Working Set Maintenance',
}
# Commands whose first parameter (bytes 1-2) is the object they act on
VT_OBJECT_COMMANDS = set(range(0xA0, 0xBA)) | {0xBD, 0x03, 0x05, 0x08, 0x09}
KEY_ACTIVATIONS = {0: 'released', 1: 'pressed', 2: 'still held', 3: 'press aborted'}

TC_COMMANDS = {
    0x0: 'Technical Capabilities',
    0x1: 'Device Descriptor',
    0x2: 'Request Value',
    0x3: 'Value',
    0x4: 'Measurement Time Interval',
    0x5: 'Measurement Distance Interval',
    0x6: 'Measurement Minimum Threshold',
    0x7: 'Measurement Maximum Threshold',
    0x8: 'Measurement Change Threshold',
    0x9: 'Peer Control Assignment',
    0xA: 'Set Value and Acknowledge',
    0xD: 'Process Data Acknowledge',
    0xE: 'Status',
    0xF: 'Client Task',
}
TC_TECHNICAL = {0: 'Request Version', 1: 'Version', 2: 'Identify Task Controller'}
TC_DEVICE_DESCRIPTOR = {
    0x0: 'Request Structure Label',
    0x1: 'Structure Label',
    0x2: 'Request Localization Label',
    0x3: 'Localization Label',
    0x4: 'Request Object-pool Transfer',
    0x5: 'Request Object-pool Transfer Response',
    0x6: 'Object-pool Transfer',
    0x7: 'Object-pool Transfer Response',
    0x8: 'Object-pool Activate/Deactivate',
    0x9: 'Object-pool Activate/Deactivate Response',
    0xA: 'Object-pool Delete',
    0xB: 'Object-pool Delete Response',
    0xC: 'Change Designator',
    0xD: 'Change Designator Response',
}
DIRECTIONS = {0: 'reverse', 1: 'forward', 2: 'error', 3: 'not available'}
SPEED_SOURCES = {0: 'wheel-based', 1: 'ground-based', 2: 'navigation-based', 3: 'blended', 4: 'simulated'}
KEY_SWITCH = {0: 'off', 1: 'not off', 2: 'error', 3: 'not available'}
CURVATURE_STATUS = {0: 'not intended to steer', 1: 'intended to steer', 2: 'error', 3: 'not available'}
DECIMAL_SYMBOLS = {0: 'comma', 1: 'point'}
TIME_FORMATS = {0: '24 h', 1: '12 h'}
DATE_FORMATS = {0: 'ddmmyyyy', 1: 'ddyyyymm', 2: 'mmyyyydd', 3: 'mmddyyyy', 4: 'yyyymmdd', 5: 'yyyyddmm'}
UNIT_SYSTEMS = {0: 'metric', 1: 'imperial/US', 2: 'US'}
MAINTAIN = {0: 'no further', 1: 'maintain', 2: 'reserved', 3: "don't care"}
# Agriculture (industry group 2) device classes, can_NAME.hpp
AG_DEVICE_CLASSES = {
    0: 'non-specific',
    1: 'tractor',
    2: 'trailer',
    3: 'secondary tillage',
    4: 'planter/seeder',
    5: 'fertilizer',
    6: 'sprayer',
    7: 'harvester',
    8: 'root harvester',
    9: 'forage',
    10: 'irrigation',
    11: 'transport/trailer',
    12: 'farm yard operations',
    13: 'powered auxiliary devices',
    14: 'special crops',
    15: 'earthwork',
    16: 'skidder',
    17: 'sensor systems',
    19: 'timber harvester',
    20: 'forwarder',
}

MAX_POOL_BYTES = 16 * 1024 * 1024  # One object pool; a pool larger than this is dropped
MAX_POOLS = 32  # Completed pools kept; the oldest go first


@lru_cache(maxsize=1)
def ddi_table() -> Dict[int, dict]:
    return {int(key): entry for key, entry in json.loads(DDI_TABLE.read_text(encoding='utf-8'))['ddis'].items()}


def ddi_name(ddi: int) -> str:
    entry = ddi_table().get(ddi)
    return f'DDI {ddi} {entry["name"]}' if entry else f'DDI {ddi}'


def ddi_value(ddi: int, raw: int) -> str:
    """A process data value in its unit, with the DDI's resolution."""
    entry = ddi_table().get(ddi)
    if entry is None or ddi in (0xDFFF, 0xE000):  # Unknown, or proprietary
        return str(raw)
    value = raw * entry['resolution']
    digits = max(0, len(f'{entry["resolution"]:g}'.partition('.')[2]))
    text = f'{value:.{digits}f}' if digits else f'{value:g}'
    return f'{text} {entry["unit"]}'.rstrip()


@dataclass
class TransferredPool:
    kind: str  # 'vt' (object pool) or 'ddop'
    source: int
    data: bytes
    timestamp: float = 0.0


def _u16(data: bytes, offset: int) -> Optional[int]:
    return int.from_bytes(data[offset : offset + 2], 'little') if len(data) >= offset + 2 else None


def _u32(data: bytes, offset: int) -> Optional[int]:
    return int.from_bytes(data[offset : offset + 4], 'little') if len(data) >= offset + 4 else None


def _object(value: Optional[int]) -> str:
    return 'none' if value in (None, 0xFFFF) else str(value)


def _speed(data: bytes) -> str:
    speed, distance = _u16(data, 0), _u32(data, 2)
    parts = []
    if speed is not None and speed <= 0xFAFF:
        parts.append(f'{speed / 1000:.3f} m/s')
    if distance is not None and distance <= 0xFAFFFFFF:
        parts.append(f'{distance / 1000:.3f} m')
    if len(data) >= 8:
        parts.append(DIRECTIONS[data[7] & 0x03])
    return ', '.join(parts)


class IsobusDecoder(J1939Decoder):
    """Passive ISOBUS decoder: J1939 plus the VT, TC and tractor/implement messages, with object pool collection."""

    name = 'ISOBUS'

    def __init__(self, preview_bytes: int = 32):
        super().__init__(preview_bytes)
        self.pools: List[TransferredPool] = []
        self._vt_pool: Dict[int, bytearray] = {}  # Sender -> object pool bytes so far
        self._timestamp = 0.0
        self._source = 0xFE

    def reset(self) -> None:
        super().reset()
        self.pools.clear()
        self._vt_pool.clear()

    @staticmethod
    def pgn_label(pgn: int) -> str:
        name = ISOBUS_PGN_NAMES.get(pgn)
        return f'PGN 0x{pgn:05X} {name}' if name else default_pgn_label(pgn)

    def describe(self, msg: can.Message) -> Optional[str]:
        self._timestamp = msg.timestamp
        self._source = msg.arbitration_id & 0xFF
        return super().describe(msg)

    def describe_payload(self, pgn: int, data: bytes) -> Optional[str]:
        handler = {
            PGN_PROCESS_DATA: self._process_data,
            PGN_WORKING_SET_MASTER: self._working_set_master,
            PGN_WORKING_SET_MEMBER: self._working_set_member,
            PGN_LANGUAGE_COMMAND: self._language,
            PGN_TIME_DATE: self._time_date,
            PGN_WHEEL_BASED_SPEED: self._wheel_speed,
            PGN_GROUND_BASED_SPEED: _speed,
            PGN_MACHINE_SELECTED_SPEED: self._machine_speed,
            PGN_MACHINE_SELECTED_SPEED_COMMAND: self._machine_speed_command,
            PGN_GUIDANCE_MACHINE_INFO: self._guidance,
            PGN_GUIDANCE_SYSTEM_COMMAND: self._guidance,
            PGN_MAINTAIN_POWER: self._maintain_power,
            PGN_HEARTBEAT: self._heartbeat,
        }.get(pgn)
        if pgn in (PGN_VT_TO_ECU, PGN_ECU_TO_VT):
            return self._vt(pgn, data)
        if handler is not None:
            return handler(data) or None
        text = super().describe_payload(pgn, data)
        if text and text.startswith('NAME ') and len(data) >= 8:
            text += self._name_extras(data)
        return text

    # Names

    @staticmethod
    def _name_extras(data: bytes) -> str:
        value = int.from_bytes(data[:8], 'little')
        industry_group = (value >> 60) & 0x7
        device_class = (value >> 49) & 0x7F
        function_instance = (value >> 35) & 0x1F
        text = f', function instance {function_instance}'
        if industry_group == 2:
            text += f', device class {device_class} ({AG_DEVICE_CLASSES.get(device_class, "unknown")})'
        else:
            text += f', device class {device_class}'
        return text

    # Virtual Terminal

    def _vt(self, pgn: int, data: bytes) -> Optional[str]:
        if not data:
            return None
        function = data[0]
        name = VT_FUNCTIONS.get(function, f'function 0x{function:02X}')
        to_vt = pgn == PGN_ECU_TO_VT
        if function == 0x11 and to_vt:
            return self._object_pool_part(data)
        if function == 0x12:
            if to_vt:
                return self._end_of_object_pool()
            return f'{name} response: ' + (
                'no error' if len(data) > 1 and data[1] == 0 else f'error 0x{data[1]:02X}' if len(data) > 1 else ''
            )
        if function == 0xFE and len(data) >= 8:
            return (
                f'{name}: active working set master 0x{data[1]:02X}, data mask {_object(_u16(data, 2))}, '
                f'soft key mask {_object(_u16(data, 4))}, busy 0x{data[6]:02X}, executing 0x{data[7]:02X}'
            )
        if function == 0xFF and len(data) >= 3:
            return f'{name}' + (' (initiating)' if data[1] & 0x01 else '') + f', VT version {data[2]}'
        if function in (0x00, 0x01) and len(data) >= 7:
            return (
                f'{name}: key {KEY_ACTIVATIONS.get(data[1], data[1])}, object {_object(_u16(data, 2))}, '
                f'parent {_object(_u16(data, 4))}, key number {data[6]}'
            )
        if function == 0x05 and len(data) >= 8:
            return f'{name}: object {_object(_u16(data, 1))} = {_u32(data, 4)}'
        if function == 0xA8 and len(data) >= 8 and to_vt:
            return f'{name}: object {_object(_u16(data, 1))} = {_u32(data, 4)}'
        if function == 0xB3 and len(data) >= 5 and to_vt:
            length = _u16(data, 3) or 0
            text = bytes(data[5 : 5 + length]).decode('latin-1', errors='replace')
            return f'{name}: object {_object(_u16(data, 1))} = "{text}"'
        if function == 0xAD and len(data) >= 5 and to_vt:
            return f'{name}: working set {_object(_u16(data, 1))} → mask {_object(_u16(data, 3))}'
        if function == 0xA0 and len(data) >= 4 and to_vt:
            return f'{name}: object {_object(_u16(data, 1))} ' + ('show' if data[3] else 'hide')
        if function == 0xA1 and len(data) >= 4 and to_vt:
            return f'{name}: object {_object(_u16(data, 1))} ' + ('enable' if data[3] else 'disable')
        if function == 0xC0:
            if to_vt and len(data) >= 6:
                return f'{name}: {_u32(data, 2)} bytes needed'
            if len(data) >= 3:
                return f'{name} response: VT version {data[1]}, ' + (
                    'enough memory' if data[2] == 0 else 'not enough memory'
                )
        if function in (0xD0, 0xD1, 0xD2) and len(data) >= 8 and to_vt:
            label = bytes(data[1:8]).decode('latin-1', errors='replace').rstrip()
            return f'{name}: "{label}"'
        if function in VT_OBJECT_COMMANDS and len(data) >= 3:
            direction = '' if to_vt or function < 0x20 else ' response'
            return f'{name}{direction}: object {_object(_u16(data, 1))}'
        return name if to_vt or function < 0x20 or function >= 0xFD else f'{name} response'

    def _object_pool_part(self, data: bytes) -> str:
        buffer = self._vt_pool.setdefault(self._source, bytearray())
        part = bytes(data[1:])
        if len(buffer) + len(part) > MAX_POOL_BYTES:
            self._vt_pool.pop(self._source, None)
            return f'Object Pool Transfer: {len(part)} bytes (pool over {MAX_POOL_BYTES} bytes, dropped)'
        buffer.extend(part)
        return f'Object Pool Transfer: {len(part)} bytes ({len(buffer)} so far)'

    def _end_of_object_pool(self) -> str:
        buffer = self._vt_pool.pop(self._source, None)
        if not buffer:
            return 'End of Object Pool'
        self._keep(TransferredPool('vt', self._source, bytes(buffer), self._timestamp))
        return f'End of Object Pool: {len(buffer)} bytes received'

    def _keep(self, pool: TransferredPool) -> None:
        self.pools.append(pool)
        del self.pools[:-MAX_POOLS]

    # Task Controller

    def _process_data(self, data: bytes) -> Optional[str]:
        if not data:
            return None
        command, high = data[0] & 0x0F, data[0] >> 4
        name = TC_COMMANDS.get(command, f'command {command}')
        if command == 0x0:
            return f'{name}: {TC_TECHNICAL.get(high, f"subcommand {high}")}'
        if command == 0x1:
            sub = TC_DEVICE_DESCRIPTOR.get(high, f'subcommand {high}')
            if high == 0x6:  # Object pool transfer: the DDOP follows
                pool = bytes(data[1:])
                if 0 < len(pool) <= MAX_POOL_BYTES:
                    self._keep(TransferredPool('ddop', self._source, pool, self._timestamp))
                return f'{name}: {sub}, {len(pool)} bytes'
            if high == 0x4 and len(data) >= 5:
                return f'{name}: {sub}, {_u32(data, 1)} bytes'
            if high in (0x5, 0x7, 0x9, 0xB) and len(data) >= 2:
                return f'{name}: {sub}, ' + ('ok' if data[1] == 0 else f'error 0x{data[1]:02X}')
            return f'{name}: {sub}'
        if command == 0xE and len(data) >= 7:  # Task Controller status
            return f'{name}: TC status 0x{data[4]:02X}, command from 0x{data[5]:02X}, command 0x{data[6]:02X}'
        if command == 0xF and len(data) >= 2:
            return f'{name}: ' + ('task active' if data[1] & 0x01 else 'no task')
        if len(data) >= 8:
            element = (data[1] << 4) | high
            ddi = _u16(data, 2)
            value = int.from_bytes(data[4:8], 'little', signed=True)
            text = f'{name}: element {element}, {ddi_name(ddi)}'
            if command in (0x3, 0xA):
                text += f' = {ddi_value(ddi, value)}'
            elif command in (0x4, 0x5, 0x6, 0x7, 0x8):
                text += f', {value}'
            elif command == 0xD:
                text += f', error 0x{data[4]:02X}'
            return text
        return name

    # Working sets

    @staticmethod
    def _working_set_master(data: bytes) -> Optional[str]:
        return f'{data[0]} member(s) in the working set' if data else None

    def _working_set_member(self, data: bytes) -> Optional[str]:
        if len(data) < 8:
            return None
        from can_explorer.core.networks.j1939_tools import J1939Name

        return f'member NAME {J1939Name.from_bytes(data).describe()}' + self._name_extras(data)

    # Tractor and implement messages

    @staticmethod
    def _language(data: bytes) -> Optional[str]:
        if len(data) < 8:
            return None
        language = bytes(data[0:2]).decode('latin-1')
        country = bytes(data[6:8]).decode('latin-1')
        return (
            f'language "{language}", country "{country}", decimal {DECIMAL_SYMBOLS.get(data[2] >> 6, "no action")}, '
            f'time {TIME_FORMATS.get((data[2] >> 4) & 0x03, "no action")}, date {DATE_FORMATS.get(data[3], data[3])}, '
            f'distance {UNIT_SYSTEMS.get(data[4] >> 6, "no action")}, units {UNIT_SYSTEMS.get(data[5] & 0x03, "no action")}'
        )

    @staticmethod
    def _time_date(data: bytes) -> Optional[str]:
        if len(data) < 8:
            return None
        seconds = data[0] / 4
        day = 0 if data[4] == 0 else (data[4] - 1) // 4 + 1
        year = data[5] + 1985
        minute_offset, hour_offset = data[6] - 125, data[7] - 125
        return (
            f'{year:04d}-{data[3]:02d}-{day:02d} {data[2]:02d}:{data[1]:02d}:{seconds:05.2f} UTC, '
            f'local offset {hour_offset:+d} h {minute_offset:+d} min'
        )

    @staticmethod
    def _wheel_speed(data: bytes) -> Optional[str]:
        text = _speed(data)
        if len(data) >= 8:
            text += f', key switch {KEY_SWITCH[(data[7] >> 2) & 0x03]}'
            if data[6] <= 250:
                text += f', max. time of tractor power {data[6]} min'
        return text

    @staticmethod
    def _machine_speed(data: bytes) -> Optional[str]:
        text = _speed(data)
        if len(data) >= 8:
            text += f', source {SPEED_SOURCES.get((data[7] >> 2) & 0x07, "reserved")}'
        return text

    @staticmethod
    def _machine_speed_command(data: bytes) -> Optional[str]:
        setpoint, limit = _u16(data, 0), _u16(data, 2)
        if setpoint is None:
            return None
        text = f'setpoint {setpoint / 1000:.3f} m/s'
        if limit is not None and limit <= 0xFAFF:
            text += f', limit {limit / 1000:.3f} m/s'
        if len(data) >= 8:
            text += f', {DIRECTIONS[data[7] & 0x03]}'
        return text

    @staticmethod
    def _guidance(data: bytes) -> Optional[str]:
        raw = _u16(data, 0)
        if raw is None:
            return None
        curvature = 'n/a' if raw > 0xFAFF else f'{raw * 0.25 - 8032:.2f} km⁻¹'
        text = f'curvature {curvature}'
        if len(data) >= 3:
            text += f', {CURVATURE_STATUS[data[2] & 0x03]}'
        return text

    @staticmethod
    def _maintain_power(data: bytes) -> Optional[str]:
        if len(data) < 2:
            return None
        return (
            f'ECU power {MAINTAIN[(data[0] >> 6) & 0x03]}, actuator power {MAINTAIN[(data[0] >> 4) & 0x03]}, '
            f'in work 0x{data[1] & 0x03:X}, ready to work 0x{(data[1] >> 2) & 0x03:X}, '
            f'park 0x{(data[1] >> 4) & 0x03:X}, transport 0x{data[1] >> 6:X}'
        )

    @staticmethod
    def _heartbeat(data: bytes) -> Optional[str]:
        if not data:
            return None
        sequence = data[0]
        return {251: 'initial', 254: 'sender error', 255: 'shutdown'}.get(sequence, f'sequence {sequence}')


def collect_pools(frames) -> Tuple[List[TransferredPool], int]:
    """The object pools and DDOPs transferred in a list of can.Messages, and the number of frames read."""
    decoder = IsobusDecoder()
    count = 0
    for message in frames:
        if message.is_extended_id and not message.is_error_frame:
            decoder.describe(message)
            count += 1
    return list(decoder.pools), count
