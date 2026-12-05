"""MCP tools for the bench features: signal generators, recorded signals as stimulus, FMU co-simulation, fault
injection (manipulation rules), AUTOSAR CanNm nodes, offline calibration (A2L + memory image), CDFX datasets, map
area edits and the measurement + calibration MF4 recording.

Tiers: everything that transmits on the bus (generators, stimulus, FMU outputs, manipulation, NM nodes) needs the
send tier (--allow-send). Offline calibration and CDFX work on files only and are available in every tier, as are
the status tools. Registered by `register_bench_tools(mcp, service)` from server.build_mcp.
"""

from typing import Any, Dict, List, Optional

from can_explorer.mcp.service import NOT_CONNECTED, CanService

SEND_TIER = ' Send tier (--allow-send): transmits on the bus.'


class BenchTools:
    """The bench state of one MCP service: generators, FMU, manipulator, NM nodes and offline calibrations."""

    def __init__(self, service: CanService):
        self.service = service
        self.bank = None
        self.sender = None
        self.fmu = None
        self.nm: Dict[int, Any] = {}
        self.offline = None

    # Generators and stimulus

    def _bank(self):
        from can_explorer.core.bench.generators import GeneratorBank, SignalSender, database_limits

        session = self.service.session
        if session is None:
            raise RuntimeError(NOT_CONNECTED)
        if self.bank is None:
            database = self.service._database
            self.sender = SignalSender(database, session.send)
            self.bank = GeneratorBank(self.sender, database_limits(database))
        return self.bank

    def start_generator(self, target: str, waveform: str, parameters: Optional[Dict[str, Any]] = None):
        from can_explorer.core.bench.generators import Generator, Waveform

        self.service._require_send()
        if target.startswith('var:'):
            return {'error': 'MCP has no simulation variables: use a Message.Signal target'}
        if self.service._database is None:
            return {'error': 'Load a database first: generators drive database signals'}
        bank = self._bank()
        generator = Generator(target, Waveform(kind=waveform, **(parameters or {})))
        for old in bank.find(target):
            bank.remove(old)
        bank.add(generator)
        if bank.running:
            bank.start_generator(generator)
        else:
            bank.start()
        return {'started': str(generator.target), 'waveform': generator.waveform.to_dict(), 'limits': generator.limits}

    def stop_generator(self, target: str = '') -> Dict[str, Any]:
        self.service._require_send()
        if self.bank is None:
            return {'stopped': []}
        stopped = [g for g in self.bank.generators if not target or g.name == target or str(g.target) == target]
        for generator in stopped:
            self.bank.remove(generator)
            self.sender.stop(generator.target.message)
        return {'stopped': [g.report for g in stopped]}

    def list_generators(self) -> Dict[str, Any]:
        if self.bank is None:
            return {'generators': []}
        return {'generators': [g.report for g in self.bank.generators], 'errors': list(self.bank.errors)}

    def replay_signals(self, path: str, signals: List[str], start=None, end=None, speed=1.0, loop=False):
        from can_explorer.core.bench.generators import recording_stimulus

        self.service._require_send()
        if self.service._database is None:
            return {'error': 'Load the database of the recording first'}
        bank = self._bank()
        generators = recording_stimulus(path, self.service._database, signals, start, end, speed, loop)
        for generator in generators:
            bank.add(generator)
            if bank.running:
                bank.start_generator(generator)
            else:
                bank.start()
        missing = sorted(set(signals) - {str(g.target) for g in generators})
        return {'replaying': [str(g.target) for g in generators], 'not_in_recording': missing}

    # FMU co-simulation

    def fmu_start(self, path: str, mappings: List[Dict[str, Any]], step: Optional[float] = None, parameters=None):
        from can_explorer.core.bench.fmu import FmuCoSimulation, FmuMapping, FmuModel, check_mappings
        from can_explorer.core.bench.generators import SignalSender

        self.service._require_send()
        session = self.service.session
        if session is None:
            return {'error': NOT_CONNECTED}
        if self.fmu is not None:
            self.fmu_stop()
        database = self.service._database
        model = FmuModel(path)
        maps = [FmuMapping.from_dict(entry) for entry in mappings]
        problems = check_mappings(model, maps, database)
        latest: Dict[str, float] = {}

        def listener(msg) -> None:
            if database is None or not msg.is_rx:
                return
            definition = database.message_definition(msg)
            if definition is None:
                return
            try:
                values = definition.decode(bytes(msg.data), decode_choices=False, allow_truncated=True)
            except Exception:  # noqa: BLE001
                return
            for name, value in values.items():
                if isinstance(value, (int, float)):
                    latest[f'{definition.name}.{name}'] = float(value)

        sender = SignalSender(database, session.send) if database is not None else None

        def write(target, value) -> None:
            if sender is None:
                raise RuntimeError('no database to encode the output')
            sender(target, value)

        simulation = FmuCoSimulation(model, maps, step, lambda target: latest.get(str(target)), write, parameters)
        session.add_message_listener(listener)
        simulation.start()
        self.fmu = (simulation, listener, sender)
        return {'running': model.path.name, 'fmi': model.fmi_version, 'step_s': simulation.step_size,
                'mapping_problems': problems}  # fmt: skip

    def fmu_status(self) -> Dict[str, Any]:
        if self.fmu is None:
            return {'running': False}
        return {'running': True, **self.fmu[0].status.to_dict()}

    def fmu_stop(self) -> Dict[str, Any]:
        if self.fmu is None:
            return {'stopped': False}
        simulation, listener, sender = self.fmu
        status = simulation.status.to_dict()
        simulation.stop()
        if sender is not None:
            sender.stop()
        if self.service.session is not None:
            self.service.session.remove_message_listener(listener)
        self.fmu = None
        return {'stopped': True, **status}

    # Fault injection

    def add_manipulation(self, rule: Dict[str, Any], seed: Optional[int] = None) -> Dict[str, Any]:
        from can_explorer.core.bench.manipulation import ManipulationRule, Manipulator

        self.service._require_send()
        session = self.service.session
        if session is None:
            return {'error': NOT_CONNECTED}
        manipulator = session.manipulator
        if manipulator is None:
            manipulator = Manipulator(lambda: self.service._database, seed=seed)
        elif seed is not None:
            manipulator.reseed(seed)
        added = manipulator.add(ManipulationRule.from_dict(rule))
        if session.manipulator is None:
            session.set_manipulator(manipulator)
        return {'added': added.name, 'state': added.state, 'rules': manipulator.report()}

    def clear_manipulations(self, name: str = '') -> Dict[str, Any]:
        self.service._require_send()
        session = self.service.session
        if session is None or session.manipulator is None:
            return {'rules': []}
        manipulator = session.manipulator
        held = manipulator.remove(name) if name else manipulator.clear()
        for frame in held:
            session._send_now(frame)
        if not manipulator.rules:
            session.set_manipulator(None)
        return {'rules': manipulator.report(), 'released_frames': len(held)}

    def manipulation_status(self) -> Dict[str, Any]:
        session = self.service.session
        if session is None or session.manipulator is None:
            return {'active': False, 'rules': []}
        manipulator = session.manipulator
        recent = [{'time': t, 'rule': r, 'action': a, 'id': f'{i:X}'} for t, r, a, i in list(manipulator.log)[-20:]]
        return {'active': manipulator.active, 'rules': manipulator.report(), 'recent': recent}

    # Network management

    def nm_start(self, node_id: int, nm_id: str, parameters: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        from can_explorer.core.bench.nm_node import NmConfig, NmNode, NmRunner

        self.service._require_send()
        session = self.service.session
        if session is None:
            return {'error': NOT_CONNECTED}
        options = dict(parameters or {})
        if isinstance(options.get('rx_base'), str):
            options['rx_base'] = int(options['rx_base'], 16)
        if node_id in self.nm:
            self.nm.pop(node_id).stop()
        runner = NmRunner(session, NmNode(NmConfig(node_id, int(str(nm_id), 16), **options)))
        runner.start()
        self.nm[node_id] = runner
        return {'started': node_id, **runner.node.status()}

    def nm_command(self, node_id: int, command: str) -> Dict[str, Any]:
        self.service._require_send()
        runner = self.nm.get(node_id)
        if runner is None:
            return {'error': f'No NM node {node_id}; start it with nm_start'}
        if command == 'request':
            runner.request()
        elif command == 'release':
            runner.release()
        elif command == 'repeat_message':
            runner.repeat_message()
        elif command == 'stop':
            runner.stop()
            del self.nm[node_id]
            return {'stopped': node_id}
        else:
            return {'error': 'command is request, release, repeat_message or stop'}
        return runner.node.status()

    def nm_status(self) -> Dict[str, Any]:
        return {'nodes': {node_id: runner.node.status() for node_id, runner in self.nm.items()}}

    # Offline calibration

    def _offline(self):
        if self.offline is None:
            raise RuntimeError('Open an A2L and an image first with offline_open')
        return self.offline

    async def offline_open(self, a2l: str, image: str, base_address: str = '0') -> Dict[str, Any]:
        from can_explorer.core.calibration.offline import OfflineCalibration

        self.offline = OfflineCalibration(a2l, image, int(str(base_address), 0))
        offline = self.offline
        missing = await offline.missing_async()
        return {'image': offline.image.describe(), 'characteristics': len(offline.characteristics()),
                'not_in_image': missing}  # fmt: skip

    async def offline_read(self, names: List[str]) -> Dict[str, Any]:
        offline = self._offline()
        values, errors = {}, {}
        for name in names:
            try:
                values[name] = (await offline.read_async(name)).as_dict()
            except Exception as e:  # noqa: BLE001
                errors[name] = str(e)
        return {'values': values, 'errors': errors}

    async def offline_write(self, name: str, value: Any, axes: Optional[List] = None) -> Dict[str, Any]:
        offline = self._offline()
        await offline.write_async(name, value, axes)
        return {'written': name, 'now': (await offline.read_async(name)).as_dict(), 'unsaved': offline.dirty}

    async def offline_edit_area(
        self, name: str, x0: int, y0: int, x1: int, y1: int, operation: str, value: Optional[float] = None
    ) -> Dict[str, Any]:
        from can_explorer.core.calibration.map_edit import Area, edit_area

        offline = self._offline()
        variable = offline.variable(name)
        current = await offline.read_async(name)
        rows = edit_area(current.value, Area.of(x0, y0, x1, y1), operation, value, (variable.minimum, variable.maximum))
        await offline.write_async(name, rows[0] if current.kind == 'CURVE' else rows)
        return {'edited': name, 'now': (await offline.read_async(name)).as_dict()}

    async def offline_dataset(self, path: str, apply: bool = True) -> Dict[str, Any]:
        """Apply a dataset file to the image, or (apply=False) save the image's values to it."""
        from can_explorer.core.calibration.calibration import load_dataset, save_dataset

        offline = self._offline()
        if apply:
            errors = await offline.apply_dataset_async(load_dataset(path))
            return {'applied': path, 'errors': errors, 'unsaved': offline.dirty}
        dataset, errors = await offline.take_dataset_async()
        save_dataset(path, dataset, offline.document)
        return {'saved': path, 'values': len(dataset), 'errors': errors}

    def offline_undo(self) -> Dict[str, Any]:
        offline = self._offline()
        return {'undone': offline.undo(), 'unsaved': offline.dirty}

    def offline_save(self, path: str = '') -> Dict[str, Any]:
        offline = self._offline()
        saved = offline.save(path or None)
        return {'saved': str(saved)}

    async def offline_compare(self, a2l: str, reference: str, other: str, base_address: str = '0') -> Dict[str, Any]:
        from can_explorer.core.calibration.offline import compare_images_async

        return await compare_images_async(a2l, reference, other, int(str(base_address), 0))

    def cdfx_update(self, template: str, dataset: str, target: str) -> Dict[str, Any]:
        from can_explorer.core.calibration.calibration import load_dataset
        from can_explorer.core.calibration.cdfx import update_cdfx

        problems = update_cdfx(template, load_dataset(dataset), target)
        return {'written': target, 'problems': problems}


def register_bench_tools(mcp, service: CanService) -> BenchTools:  # noqa: C901 - a flat list of registrations
    bench = BenchTools(service)

    # Offline calibration and status: no bus traffic

    @mcp.tool(
        name='offline_open',
        title='Open an A2L with a memory image',
        description='Open an A2L together with a memory image (Intel HEX, S-record, or binary placed at base_address, '
        'hex) to read and change characteristics without an ECU. Lists the characteristics whose memory is not in '
        'the image.',
    )
    async def offline_open(a2l: str, image: str, base_address: str = '0') -> Dict[str, Any]:
        return await bench.offline_open(a2l, image, base_address)

    @mcp.tool(
        name='offline_read',
        title='Read characteristics from the image',
        description='Read characteristics (by A2L name) from the opened memory image, as physical values with axes.',
    )
    async def offline_read(names: List[str]) -> Dict[str, Any]:
        return await bench.offline_read(names)

    @mcp.tool(
        name='offline_write',
        title='Change a characteristic in the image',
        description='Write a characteristic of the opened image (a number, a list, map rows values[y][x] or a text), '
        'checked against the A2L limits. Changes the image in memory; offline_save writes the file.',
    )
    async def offline_write(name: str, value: Any, axes: Optional[List] = None) -> Dict[str, Any]:
        return await bench.offline_write(name, value, axes)

    @mcp.tool(
        name='offline_edit_area',
        title='Edit an area of a curve or map',
        description='Edit the cells (x0,y0)-(x1,y1) of a curve or map in the opened image: operation set, add, '
        'multiply (with value), interpolate (between the corners) or smooth. Refused as a whole when a value would '
        'leave the A2L limits.',
    )
    async def offline_edit_area(
        name: str, x0: int, y0: int, x1: int, y1: int, operation: str, value: Optional[float] = None
    ) -> Dict[str, Any]:
        return await bench.offline_edit_area(name, x0, y0, x1, y1, operation, value)

    @mcp.tool(
        name='offline_dataset',
        title='Apply or save a dataset (image)',
        description='apply=true writes a dataset file (JSON, DCM or CDFX) into the opened image; apply=false saves '
        "the image's characteristic values to a JSON or DCM file.",
    )
    async def offline_dataset(path: str, apply: bool = True) -> Dict[str, Any]:
        return await bench.offline_dataset(path, apply)

    @mcp.tool(
        name='offline_undo',
        title='Undo the last image change',
        description='Undo the last offline_write, offline_edit_area or applied dataset of the opened image.',
    )
    async def offline_undo() -> Dict[str, Any]:
        return bench.offline_undo()

    @mcp.tool(
        name='offline_save',
        title='Save the changed image',
        description='Write the changed image in its original format (to path, else over the opened file): HEX and '
        'S-record files keep their layout, only the records with changed bytes are rewritten.',
    )
    async def offline_save(path: str = '') -> Dict[str, Any]:
        return bench.offline_save(path)

    @mcp.tool(
        name='offline_compare',
        title='Compare two images through the A2L',
        description='Compare two memory images of the same A2L by characteristic (not by byte) and list what differs.',
    )
    async def offline_compare(a2l: str, reference: str, other: str, base_address: str = '0') -> Dict[str, Any]:
        return await bench.offline_compare(a2l, reference, other, base_address)

    @mcp.tool(
        name='cdfx_update',
        title='Write values into a CDFX file',
        description='Write the values of a dataset file (JSON, DCM or CDFX) into a copy of an existing CDFX file '
        '(template), keeping its structure, maturity and history. New CDFX files cannot be created (the CDF schema '
        'is not public).',
    )
    async def cdfx_update(template: str, dataset: str, target: str) -> Dict[str, Any]:
        return bench.cdfx_update(template, dataset, target)

    @mcp.tool(
        name='xcp_record',
        title='Record measurements and calibration to MF4',
        description='start=true records the measurements (xcp_measure) and calibration changes (xcp_write) of the XCP '
        'session from now on; start=false writes them to the MF4 file `path` (needs the mf4 extra).',
    )
    async def xcp_record(start: bool, path: str = '') -> Dict[str, Any]:
        if start:
            return service._xcp.start_recording()
        return service._xcp.save_recording(path)

    @mcp.tool(
        name='bench_status',
        title='Generators, FMU, fault injection and NM',
        description='The running signal generators, FMU co-simulation, fault injection rules (with recent changes) '
        'and NM nodes of this server.',
    )
    async def bench_status() -> Dict[str, Any]:
        return {
            **bench.list_generators(),
            'fmu': bench.fmu_status(),
            'manipulation': bench.manipulation_status(),
            **bench.nm_status(),
        }

    if not service.allow_send:
        return bench

    @mcp.tool(
        name='start_generator',
        title='Start a signal generator',
        description='Drive a database signal (target "Message.Signal") with a waveform: constant, steps, ramp, sine, '
        'square, triangle, sawtooth, random_uniform, random_gaussian or table. parameters: amplitude, offset, period, '
        'phase (deg), delay, repetitions, duty, values, points [[t, v], …], interpolation, seed. The message is sent '
        'every cycle time of the database (else 100 ms); values are clamped to the signal range.' + SEND_TIER,
    )
    async def start_generator(target: str, waveform: str, parameters: Optional[Dict[str, Any]] = None):
        return bench.start_generator(target, waveform, parameters)

    @mcp.tool(
        name='stop_generator',
        title='Stop signal generators',
        description='Stop the generator of a target (all generators when target is empty) and its message.' + SEND_TIER,
    )
    async def stop_generator(target: str = '') -> Dict[str, Any]:
        return bench.stop_generator(target)

    @mcp.tool(
        name='replay_signals',
        title='Replay recorded signals',
        description='Replay signals ("Message.Signal") of a log file as stimulus at their recorded times (divided by '
        'speed), optionally a window start/end (s) and looping.' + SEND_TIER,
    )
    async def replay_signals(
        path: str, signals: List[str], start: Optional[float] = None, end: Optional[float] = None,
        speed: float = 1.0, loop: bool = False,
    ) -> Dict[str, Any]:  # fmt: skip
        return bench.replay_signals(path, signals, start, end, speed, loop)

    @mcp.tool(
        name='fmu_start',
        title='Run an FMU on the bus',
        description='Run an FMI 2.0/3.0 co-simulation FMU in real time: mappings [{fmu, target "Message.Signal", '
        'direction input|output, scale, offset}] feed inputs from received signals and send outputs in their '
        'messages. Needs the fmi extra. Reports overruns.' + SEND_TIER,
    )
    async def fmu_start(
        path: str, mappings: List[Dict[str, Any]], step: Optional[float] = None,
        parameters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:  # fmt: skip
        return bench.fmu_start(path, mappings, step, parameters)

    @mcp.tool(name='fmu_stop', title='Stop the FMU', description='Stop the running FMU co-simulation.' + SEND_TIER)
    async def fmu_stop() -> Dict[str, Any]:
        return bench.fmu_stop()

    @mcp.tool(
        name='add_manipulation',
        title='Add a fault injection rule',
        description='Change the frames this server sends: rule {name, action, selector (filter like "100-1FF" or a '
        'message name), every, probability, delay, delay_max, cycle, count, gap, window, signal, value, bits, dlc, '
        'start_after, duration, start_condition, stop_condition}. Actions: drop, delay, min_cycle, burst, duplicate, '
        'reorder, set_signal, offset_signal, freeze_signal, flip_bits, set_dlc. seed makes it repeatable.' + SEND_TIER,
    )
    async def add_manipulation(rule: Dict[str, Any], seed: Optional[int] = None) -> Dict[str, Any]:
        return bench.add_manipulation(rule, seed)

    @mcp.tool(
        name='clear_manipulations',
        title='Remove fault injection rules',
        description='Remove the rule called name, or all rules when name is empty.' + SEND_TIER,
    )
    async def clear_manipulations(name: str = '') -> Dict[str, Any]:
        return bench.clear_manipulations(name)

    @mcp.tool(
        name='nm_start',
        title='Start an AUTOSAR NM node',
        description='Start an AUTOSAR CanNm node (node_id, its NM PDU identifier nm_id hex); parameters: rx_base (hex), '
        'rx_count, cycle_time, timeout, repeat_message_time, wait_bus_sleep_time, passive_wakeup, length. It starts '
        'in bus sleep; nm_command request wakes the network.' + SEND_TIER,
    )
    async def nm_start(node_id: int, nm_id: str, parameters: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return bench.nm_start(node_id, nm_id, parameters)

    @mcp.tool(
        name='nm_command',
        title='Request, release or stop an NM node',
        description='command: request (network requested), release, repeat_message (send the Repeat Message Request '
        'bit) or stop.' + SEND_TIER,
    )
    async def nm_command(node_id: int, command: str) -> Dict[str, Any]:
        return bench.nm_command(node_id, command)

    return bench
