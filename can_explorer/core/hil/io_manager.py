"""The open I/O devices of a bench, polled in the background.

Each device is opened under an **alias** (`daq`, `relays`), which bindings and tests use: `io:daq/ai0`. Every
device gets one worker thread; device calls (which block) run there, never on the event loop.

- `poll()` reads every input of every device once (a device still busy with the previous read is skipped); `start`
  polls every `poll_period` seconds on the asyncio loop. Changed values go to the listeners
  (`add_listener(callback(alias, channel, value, timestamp))`), which is how bindings and recordings see them.
- `write(alias, channel, value)` checks the value at once (an input, a wrong type or a value outside the channel's
  range raise IoError before anything is sent) and queues it on the device's thread; listeners hear the new output
  value at once. A failure later on is kept in `errors` and reported through `on_error`.
- **Force** (override): `force` fixes a channel's value. A forced output is written and then ignores `write` until
  `release`; a forced input reports the forced value instead of what the device reads, so bindings and tests can be
  tried without wiring. `forced` lists them (the GUI shows a banner while any is active); `stop` releases them all.
- `safe_state()` releases all forces and writes every output's safe value (core/hil/io.py ChannelInfo.safe_value);
  `close` does the same before closing.

The device list is saved in workspaces (`to_list`, `apply`). Qt-free.
"""

import asyncio
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from can_explorer.core.hil.io import ChannelInfo, IoDevice, IoError, Sample, open_device
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)

Listener = Callable[[str, str, Any, float], None]  # (alias, channel, value, timestamp)
HISTORY = 600


def _check_alias(alias: str) -> str:
    alias = str(alias).strip()
    if not alias or any(character in alias for character in '/: '):
        raise IoError(f'{alias!r} is not a device alias: use a short name without spaces, "/" or ":"')
    return alias


@dataclass
class OpenDevice:
    alias: str
    driver: str
    device_id: str
    options: Dict[str, Any]
    device: IoDevice
    executor: ThreadPoolExecutor
    samples: Dict[str, Sample] = field(default_factory=dict)
    history: Dict[str, Deque[Tuple[float, float]]] = field(default_factory=dict)
    written: Dict[str, Any] = field(default_factory=dict)  # Last value requested per output
    reading: Optional[Future] = None
    error: str = ''

    def channel(self, name: str) -> ChannelInfo:
        return self.device.channel(name)


class IoManager:
    def __init__(self, poll_period: float = 0.05, on_error: Optional[Callable[[str], None]] = None):
        self.poll_period = poll_period
        self.devices: Dict[str, OpenDevice] = {}
        self.forced: Dict[str, Any] = {}  # 'alias/channel' -> value
        self.errors: List[str] = []
        self.on_error = on_error
        self._listeners: List[Listener] = []
        self._task: Optional[asyncio.Task] = None

    # Devices

    def open(self, alias: str, driver: str, device_id: str = '', **options: Any) -> OpenDevice:
        """Open a device under an alias (blocks while the driver connects)."""
        alias = _check_alias(alias)
        if alias in self.devices:
            raise IoError(f'A device is open as {alias!r} already')
        device = open_device(driver, device_id, **options)
        entry = OpenDevice(
            alias,
            driver,
            device_id,
            dict(options),
            device,
            ThreadPoolExecutor(max_workers=1, thread_name_prefix=f'io-{alias}'),
        )
        for channel in device.channels():
            entry.history[channel.name] = deque(maxlen=HISTORY)
            if channel.output and channel.safe_value is not None:
                entry.written[channel.name] = channel.safe_value
        self.devices[alias] = entry
        return entry

    async def open_async(self, alias: str, driver: str, device_id: str = '', **options: Any) -> OpenDevice:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: self.open(alias, driver, device_id, **options))

    def close(self, alias: str) -> List[str]:
        """Write the device's safe values and close it; returns the errors."""
        entry = self.devices.pop(alias, None)
        if entry is None:
            return []
        for key in [key for key in self.forced if key.partition('/')[0] == alias]:
            del self.forced[key]
        errors = entry.executor.submit(entry.device.safe_state).result()
        entry.executor.submit(entry.device.close).result()
        entry.executor.shutdown(wait=True)
        return errors

    def close_all(self) -> List[str]:
        self.stop()
        errors = []
        for alias in list(self.devices):
            errors += [f'{alias}: {error}' for error in self.close(alias)]
        return errors

    def device(self, alias: str) -> OpenDevice:
        try:
            return self.devices[alias]
        except KeyError:
            raise IoError(f'No I/O device is open as {alias!r}') from None

    def channel_infos(self) -> Dict[str, ChannelInfo]:
        """Every channel by 'alias/channel', for checking bindings."""
        return {f'{alias}/{c.name}': c for alias, entry in self.devices.items() for c in entry.device.channels()}

    # Listeners

    def add_listener(self, callback: Listener) -> None:
        if callback not in self._listeners:
            self._listeners.append(callback)

    def remove_listener(self, callback: Listener) -> None:
        if callback in self._listeners:
            self._listeners.remove(callback)

    def _notify(self, alias: str, channel: str, value: Any, timestamp: float) -> None:
        for callback in list(self._listeners):
            try:
                callback(alias, channel, value, timestamp)
            except Exception as e:  # noqa: BLE001 - one listener must not stop the others
                logger.warning(f'I/O listener failed: {e}')

    def _error(self, text: str) -> None:
        if text not in self.errors:
            self.errors.append(text)
            del self.errors[:-50]
        logger.warning(f'I/O: {text}')
        if self.on_error is not None:
            self.on_error(text)

    # Reading

    def value(self, alias: str, channel: str) -> Any:
        """The latest value of a channel (forced value, last sample, or the last value written to an output)."""
        key = f'{alias}/{channel}'
        if key in self.forced:
            return self.forced[key]
        entry = self.device(alias)
        entry.channel(channel)
        sample = entry.samples.get(channel)
        if sample is not None:
            return sample.value
        return entry.written.get(channel)

    def _store(self, entry: OpenDevice, samples: Dict[str, Sample]) -> None:
        for name, sample in samples.items():
            key = f'{entry.alias}/{name}'
            previous = entry.samples.get(name)
            entry.samples[name] = sample
            if isinstance(sample.value, (int, float)):
                entry.history[name].append((sample.timestamp, float(sample.value)))
            if key in self.forced:
                continue
            if previous is None or previous.value != sample.value:
                self._notify(entry.alias, name, sample.value, sample.timestamp)

    def poll_sync(self) -> None:
        """Read every device's inputs now, on the calling thread's behalf (waits for each device)."""
        for entry in list(self.devices.values()):
            try:
                samples = entry.executor.submit(entry.device.read).result()
            except Exception as e:  # noqa: BLE001
                entry.error = str(e)
                self._error(f'{entry.alias}: reading failed: {e}')
                continue
            entry.error = ''
            self._store(entry, samples)

    async def poll(self) -> None:
        """Read every device's inputs once, without blocking the event loop."""
        loop = asyncio.get_running_loop()
        waits = []
        for entry in list(self.devices.values()):
            if entry.reading is not None and not entry.reading.done():
                continue  # The device is still busy with the previous read
            entry.reading = entry.executor.submit(entry.device.read)
            waits.append((entry, asyncio.wrap_future(entry.reading, loop=loop)))
        for entry, wait in waits:
            try:
                samples = await wait
            except Exception as e:  # noqa: BLE001
                entry.error = str(e)
                self._error(f'{entry.alias}: reading failed: {e}')
                continue
            entry.error = ''
            if entry.alias in self.devices:
                self._store(entry, samples)

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        next_time = loop.time()
        while True:
            await self.poll()
            next_time += self.poll_period
            delay = next_time - loop.time()
            if delay < 0:  # Slower than the period: start again from now instead of catching up
                next_time, delay = loop.time(), 0.0
            await asyncio.sleep(delay)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if not self.running:
            self._task = asyncio.get_running_loop().create_task(self._run(), name='I/O polling')

    def stop(self) -> None:
        """Stop polling and release every force."""
        if self._task is not None:
            self._task.cancel()
            self._task = None
        self.release_all()

    # Writing

    def write(self, alias: str, channel: str, value: Any, wait: bool = False) -> Future:
        """Check and queue a write to an output. A forced output keeps its forced value (the write is dropped).
        With `wait`, blocks until the device took it (and raises its error)."""
        entry = self.device(alias)
        info = entry.channel(channel)
        value = info.check(value)
        if f'{alias}/{channel}' in self.forced:
            future: Future = Future()
            future.set_result(self.forced[f'{alias}/{channel}'])
            return future
        future = self._submit_write(entry, channel, value)
        if wait:
            future.result()
        return future

    def _submit_write(self, entry: OpenDevice, channel: str, value: Any) -> Future:
        previous = entry.written.get(channel)
        entry.written[channel] = value
        future = entry.executor.submit(entry.device.write, channel, value)
        if previous != value:  # Listeners (recordings) see the requested output value, on the caller's thread
            self._notify(entry.alias, channel, value, time.time())

        def done(result: Future) -> None:
            error = result.exception()
            if error is not None:
                entry.written[channel] = previous
                self._error(f'{entry.alias}/{channel}: writing {value!r} failed: {error}')

        future.add_done_callback(done)
        return future

    def configure(self, alias: str, channel: str, wait: bool = True, **settings: Any) -> Future:
        entry = self.device(alias)
        entry.channel(channel)
        future = entry.executor.submit(entry.device.configure, channel, **settings)
        if wait:
            future.result()
        return future

    # Force

    def force(self, alias: str, channel: str, value: Any) -> None:
        """Override a channel: an output is written and keeps this value, an input reports it."""
        entry = self.device(alias)
        info = entry.channel(channel)
        key = f'{alias}/{channel}'
        if info.output:
            value = info.check(value)
            self._submit_write(entry, channel, value).result()
        self.forced[key] = value
        self._notify(alias, channel, value, time.time())

    def release(self, alias: str, channel: str) -> None:
        """End an override. An input reports what the device reads again; an output keeps its value until the next
        write."""
        key = f'{alias}/{channel}'
        if self.forced.pop(key, None) is None:
            return
        entry = self.devices.get(alias)
        if entry is not None and not entry.channel(channel).output:
            sample = entry.samples.get(channel)
            if sample is not None:
                self._notify(alias, channel, sample.value, sample.timestamp)

    def release_all(self) -> None:
        for key in list(self.forced):
            alias, _, channel = key.partition('/')
            self.release(alias, channel)

    def safe_state(self) -> List[str]:
        """Release every force and write the safe value of every output of every device; returns the errors."""
        self.forced.clear()
        errors = []
        for alias, entry in list(self.devices.items()):
            try:
                device_errors = entry.executor.submit(entry.device.safe_state).result()
            except Exception as e:  # noqa: BLE001
                device_errors = [str(e)]
            errors += [f'{alias}: {error}' for error in device_errors]
            for channel in entry.device.channels():
                if channel.output and channel.safe_value is not None:
                    entry.written[channel.name] = channel.safe_value
        return errors

    # Description and workspaces

    def describe(self) -> List[Dict[str, Any]]:
        devices = []
        for alias, entry in self.devices.items():
            channels = []
            for channel in entry.device.channels():
                key = f'{alias}/{channel.name}'
                sample = entry.samples.get(channel.name)
                channels.append(
                    {
                        **channel.to_dict(),
                        'endpoint': f'io:{key}',
                        'value': self.value(alias, channel.name),
                        'timestamp': sample.timestamp if sample is not None else None,
                        'clock': sample.clock if sample is not None else '',
                        'forced': key in self.forced,
                    }
                )
            try:
                description = entry.device.describe().to_dict()
            except Exception as e:  # noqa: BLE001 - informative only
                description = {'driver': entry.driver, 'device_id': entry.device_id, 'error': str(e)}
            devices.append({'alias': alias, **description, 'error': entry.error, 'channels': channels})
        return devices

    def to_list(self) -> List[Dict[str, Any]]:
        return [
            {'alias': alias, 'driver': entry.driver, 'device_id': entry.device_id, 'options': entry.options}
            for alias, entry in self.devices.items()
        ]

    def apply(self, entries: List[Dict[str, Any]]) -> List[str]:
        """Open the devices of a saved list (closing the open ones first); returns the problems."""
        problems = self.close_all()
        for entry in entries or []:
            try:
                self.open(
                    str(entry['alias']),
                    str(entry['driver']),
                    str(entry.get('device_id', '')),
                    **entry.get('options', {}),
                )
            except Exception as e:  # noqa: BLE001 - a missing device must not stop the others
                problems.append(f'I/O device {entry.get("alias")}: {e}')
        return problems
