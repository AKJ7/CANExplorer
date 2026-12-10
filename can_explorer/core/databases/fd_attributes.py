"""CAN FD settings of database messages, from the Vector DBC attributes."""

from typing import Any, Optional


def _number(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def is_fd_message(message) -> bool:
    """Whether a database message is a CAN FD frame: its frame format (VFrameFormat, which cantools reads as
    `is_fd`), or more than 8 data bytes."""
    return bool(getattr(message, 'is_fd', False)) or (getattr(message, 'length', 0) or 0) > 8


def bitrate_switch_of(message, database=None, default: bool = True) -> bool:
    """Whether a CAN FD database message is sent with bit rate switching (BRS): the message's DBC attribute
    CANFD_BRS, else that attribute's default in `database` (a cantools database, or an object holding one as
    `.database`), else `default`. Always False for a classic CAN message."""
    if not is_fd_message(message):
        return False
    attributes = getattr(getattr(message, 'dbc', None), 'attributes', None) or {}
    value = _number(attributes['CANFD_BRS'].value) if 'CANFD_BRS' in attributes else None
    if value is None and database is not None:
        dbc = getattr(getattr(database, 'database', database), 'dbc', None)
        definition = (getattr(dbc, 'attribute_definitions', None) or {}).get('CANFD_BRS')
        value = _number(getattr(definition, 'default_value', None))
    return bool(value) if value is not None else default
