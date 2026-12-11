"""Named registries that built-in features and plugins (core/app/plugins.py) add to.

A registry maps names to items and remembers who added each one (`owner`: BUILTIN or a plugin name), so a plugin's
contributions can be withdrawn together when it is disabled. Built-ins register first and always win a name clash;
between plugins the first one wins. Observers are told about every change (the GUI rebuilds its lists).

This module imports nothing from the rest of CANExplorer, so any core module can hold a registry.
"""

import inspect
import logging
import weakref
from collections.abc import Mapping, Sequence
from typing import Any, Callable, Dict, Generic, Iterator, List, Optional, Tuple, TypeVar

logger = logging.getLogger(__name__)

BUILTIN = 'builtin'

T = TypeVar('T')


class Registry(Generic[T]):
    def __init__(self, kind: str):
        self.kind = kind  # What it holds, for messages: 'protocol decoder', 'log format', …
        self._items: Dict[str, T] = {}
        self._owners: Dict[str, str] = {}
        self._observers: List[Callable[[], Optional[Callable[[], None]]]] = []  # Weak references

    def add(self, name: str, item: T, owner: str = BUILTIN) -> str:
        """Add `item` as `name`. Returns '' when added, else why not (the name is taken)."""
        name = str(name)
        if not name:
            return f'a {self.kind} needs a name'
        if name in self._items:
            holder = self._owners[name]
            if holder == owner:
                return f'{self.kind} {name!r} was added twice'
            by = 'a built-in' if holder == BUILTIN else f'plugin {holder!r}'
            return f'{self.kind} {name!r} is already provided by {by}'
        self._items[name] = item
        self._owners[name] = owner
        self._changed()
        return ''

    def remove_owner(self, owner: str) -> List[str]:
        """Withdraw everything `owner` added; returns the names removed."""
        names = [name for name, holder in self._owners.items() if holder == owner]
        for name in names:
            del self._items[name]
            del self._owners[name]
        if names:
            self._changed()
        return names

    def owner_of(self, name: str) -> Optional[str]:
        return self._owners.get(name)

    def get(self, name: str, default: Any = None) -> Any:
        return self._items.get(name, default)

    def items(self) -> List[Tuple[str, T]]:
        return list(self._items.items())

    def names(self, owner: Optional[str] = None) -> List[str]:
        return [name for name, holder in self._owners.items() if owner is None or holder == owner]

    def __contains__(self, name: object) -> bool:
        return name in self._items

    def __len__(self) -> int:
        return len(self._items)

    def __getitem__(self, name: str) -> T:
        return self._items[name]

    def on_change(self, callback: Callable[[], None]) -> None:
        """Call `callback()` after every change. A bound method is held weakly, so an observer object that goes away
        (a closed window's controller) drops out by itself."""
        self._observers.append(weakref.WeakMethod(callback) if inspect.ismethod(callback) else lambda: callback)

    def remove_observer(self, callback: Callable[[], None]) -> None:
        self._observers = [ref for ref in self._observers if ref() not in (None, callback)]

    def _changed(self) -> None:
        for ref in list(self._observers):
            callback = ref()
            if callback is None:
                self._observers.remove(ref)
                continue
            try:
                callback()
            except RuntimeError as e:  # A Qt observer whose C++ object was deleted
                logger.debug(f'{self.kind} registry observer dropped: {e}')
                self._observers.remove(ref)
            except Exception as e:  # noqa: BLE001 - one observer must not stop the others
                logger.error(f'{self.kind} registry observer {callback} failed: {e}')


class LiveMapping(Mapping):
    """A read-only dict computed on every access, for module-level names that used to be fixed dicts (e.g.
    PROTOCOL_DECODERS) and now follow a registry: callers that imported the name see plugins come and go."""

    def __init__(self, compute: Callable[[], Mapping]):
        self._compute = compute

    def __getitem__(self, key):
        return self._compute()[key]

    def __iter__(self) -> Iterator:
        return iter(self._compute())

    def __len__(self) -> int:
        return len(self._compute())

    def __repr__(self) -> str:
        return repr(dict(self._compute()))


class LiveTuple(Sequence):
    """A read-only tuple computed on every access (like LiveMapping). `+` gives another live tuple, so
    `READ_SUFFIXES + ('.ldf',)` evaluated at import time keeps following the registry."""

    def __init__(self, compute: Callable[[], Sequence]):
        self._compute = compute

    def __getitem__(self, index):
        return tuple(self._compute())[index]

    def __len__(self) -> int:
        return len(tuple(self._compute()))

    def __iter__(self):
        return iter(tuple(self._compute()))

    def __contains__(self, item: object) -> bool:
        return item in tuple(self._compute())

    def __add__(self, other: Sequence) -> 'LiveTuple':
        return LiveTuple(lambda: tuple(self._compute()) + tuple(other))

    def __radd__(self, other: Sequence) -> 'LiveTuple':
        return LiveTuple(lambda: tuple(other) + tuple(self._compute()))

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Sequence) and tuple(self) == tuple(other)

    def __hash__(self) -> int:
        return hash(tuple(self))

    def __repr__(self) -> str:
        return repr(tuple(self._compute()))
