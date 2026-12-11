"""The ETAS interface against a simulated BOA library, loaded through python-can's own binding (can.interfaces.etas.boa)
with a fake ctypes.windll: the calls it makes, the configuration it opens the controller with, and what it releases
when opening fails. Constants and layouts: ETAS's BOA headers (ocican.h, ocicanio.h, ocicanfd.h)."""

import ctypes
import importlib
import sys
from types import SimpleNamespace

import can
import pytest
from can.exceptions import CanInitializationError, CanInterfaceNotImplementedError

from can_explorer.core.interfaces import etas
from can_explorer.core.interfaces.channel_detection import UNAVAILABLE, probe_backend

CHANNEL = 'ETAS://USB/SuperCAN:3c04469d/CAN:0'
BOA_MODULES = ('can.interfaces.etas.boa', 'can.interfaces.etas')
RELEASE = [
    'OCI_DestroyCANTxQueue',
    'OCI_DestroyCANRxQueue',
    'OCI_CloseCANController',
    'OCI_DestroyCANController',
    'CSI_DestroyProtocolTree',
]


def _target(argument):
    """The object behind ctypes.byref(...)."""
    return getattr(argument, '_obj', argument)


class FakeFunction:
    def __init__(self, library, name):
        self.library = library
        self.__name__ = name
        self.errcheck = None

    def __call__(self, *arguments):
        self.library.calls.append(self.__name__)
        handler = FakeBoa.__dict__.get(f'_{self.__name__}')  # Simulated by _install_handlers, else succeeds
        result = handler(self.library, *arguments) if handler is not None else 0
        result = 0 if result is None else result
        return self.errcheck(result, self, arguments) if self.errcheck is not None else result


class FakeBoa:
    """dll-csiBind and dll-ocdProxy in one: the functions the tests need simulated, the others succeed."""

    def __init__(self):
        self.calls = []
        self.functions = {}
        self.capabilities = dict(samplesPerBit=etas.ONE_SAMPLE_PER_BIT | etas.THREE_SAMPLES_PER_BIT, canFDSupport=0)
        self.capabilities_error = 0
        self.open_result = 0
        self.error_texts = {}
        self.configuration = None
        self.filters = []
        self.sent = []
        self.received = []
        self.tree = None

    def __getattr__(self, name):
        if not name.startswith(('OCI_', 'CSI_')):
            raise AttributeError(name)
        return self.functions.setdefault(name, FakeFunction(self, name))


def _install_handlers():
    def create_controller(library, uri, version, tree, controller):
        library.uri = uri
        _target(controller).value = 7

    def capabilities(library, controller, out):
        if library.capabilities_error:
            return library.capabilities_error
        for field, value in library.capabilities.items():
            setattr(_target(out), field, value)

    def open_controller(library, controller, configuration, properties):
        library.configuration = _target(configuration)
        return library.open_result

    def get_error(library, handle, code, text, size):
        message = library.error_texts.get(code)
        if message is None:
            return 0x1
        ctypes.memmove(text, message.encode() + b'\0', len(message) + 1)

    def timer_capabilities(library, controller, out):
        _target(out).tickFrequency = 1_000_000

    def timer_value(library, controller, out):
        _target(out).value = 5_000_000

    def add_filters(library, queue, filters, count):
        library.filters = [(filters[i].contents.frameIDValue, filters[i].contents.frameIDMask) for i in range(count)]

    def write(library, queue, timeout, messages, count, remaining):
        message = messages[0].contents
        library.sent.append((message.type, message.data.txMessage.frameID, bytes(message.data.txMessage.data)))

    def read(library, queue, timeout, messages, size, count, remaining):
        if not library.received:
            _target(count).value = 0
            return
        frame_id, data, time_stamp = library.received.pop(0)
        boa = sys.modules['can.interfaces.etas.boa']
        message = messages[0].contents
        message.type = boa.OCI_CAN_RX_MESSAGE.value
        message.data.rxMessage.frameID = frame_id
        message.data.rxMessage.dlc = len(data)
        message.data.rxMessage.data = tuple(data) + (0,) * (8 - len(data))
        message.data.rxMessage.timeStamp = time_stamp
        _target(count).value = 1

    def create_tree(library, filter_text, node_range, tree):
        if library.tree is not None:
            _target(tree).contents = library.tree

    handlers = {
        'OCI_CreateCANControllerNoSearch': create_controller,
        'OCI_GetCANControllerCapabilities': capabilities,
        'OCI_OpenCANController': open_controller,
        'OCI_GetError': get_error,
        'OCI_GetTimerCapabilities': timer_capabilities,
        'OCI_GetTimerValue': timer_value,
        'OCI_AddCANFrameFilterEx': add_filters,
        'OCI_WriteCANDataEx': write,
        'OCI_ReadCANDataEx': read,
        'CSI_CreateProtocolTree': create_tree,
    }
    for name, function in handlers.items():
        setattr(FakeBoa, f'_{name}', function)


_install_handlers()


@pytest.fixture
def boa(monkeypatch):
    library = FakeBoa()
    monkeypatch.setattr(ctypes, 'windll', SimpleNamespace(LoadLibrary=lambda name: library), raising=False)
    for name in BOA_MODULES:
        sys.modules.pop(name, None)
    importlib.import_module('can.interfaces.etas.boa')
    yield library
    for name in BOA_MODULES:
        sys.modules.pop(name, None)
    if hasattr(can.interfaces, 'etas'):
        delattr(can.interfaces, 'etas')


def _released(library):
    return [call for call in library.calls if call in RELEASE]


def test_capability_layout_matches_the_boa_header(boa):
    # ocicanio.h: fifteen uint32 fields from samplesPerBit to canBusParticipationMode (python-can adds canTxPolicies)
    module = sys.modules['can.interfaces.etas.boa']
    offsets = {'samplesPerBit': 0, 'canFDSupport': 28, 'canFDMaxDataRate': 40, 'canFDTxConfig_Mode': 52}
    for field, offset in offsets.items():
        assert getattr(module.OCI_CANControllerCapabilities, field).offset == offset
    assert module.OCI_CAN_THREE_SAMPLES_PER_BIT == etas.THREE_SAMPLES_PER_BIT


def test_the_etas_interface_is_this_backend():
    assert can.interfaces.BACKENDS['etas'] == ('can_explorer.core.interfaces.etas', 'EtasBus')


def test_without_boa_the_interface_is_unavailable_not_an_error(monkeypatch):
    monkeypatch.setattr(etas, 'BOA_MODULE', 'can_explorer_no_such_module')
    with pytest.raises(CanInterfaceNotImplementedError, match='ETAS BOA is not available'):
        etas.load_boa()
    with pytest.raises(CanInterfaceNotImplementedError):
        etas.EtasBus(CHANNEL)
    probe = probe_backend('etas')
    assert probe.status == UNAVAILABLE and 'ETAS BOA' in probe.detail


def test_classic_can_samples_three_times_where_the_controller_can(boa):
    bus = etas.EtasBus(CHANNEL, bitrate=250_000, can_filters=[{'can_id': 0x123, 'can_mask': 0x7FF}])
    try:
        configuration = boa.configuration
        assert boa.uri == CHANNEL.encode()
        assert configuration.baudrate == 250_000
        assert configuration.samplesPerBit == etas.THREE_SAMPLES_PER_BIT
        assert (configuration.samplePoint, configuration.BTL_Cycles, configuration.SJW) == (80, 10, 1)
        assert not configuration.canFDEnabled
        assert boa.filters == [(0x123, 0x7FF)]  # python-can's own backend dropped the filters
        assert bus.protocol == can.CanProtocol.CAN_20
    finally:
        bus.shutdown()
    assert _released(boa) == RELEASE


def test_classic_can_samples_once_where_the_controller_cannot_sample_three_times(boa):
    boa.capabilities['samplesPerBit'] = etas.ONE_SAMPLE_PER_BIT
    etas.EtasBus(CHANNEL).shutdown()
    assert boa.configuration.samplesPerBit == etas.ONE_SAMPLE_PER_BIT


def test_can_fd_samples_once_with_the_given_timing(boa):
    boa.capabilities.update(canFDSupport=etas.CANFD_SUPPORT, canFDMaxDataRate=8_000_000)
    bus = etas.EtasBus(CHANNEL, fd=True, data_bitrate=5_000_000, data_sample_point=75, data_btl_cycles=16)
    try:
        configuration = boa.configuration
        assert configuration.canFDEnabled
        assert configuration.samplesPerBit == etas.ONE_SAMPLE_PER_BIT
        fd = configuration.canFDConfig
        assert (fd.dataBitRate, fd.dataSamplePoint, fd.dataBTL_Cycles, fd.dataSJW) == (5_000_000, 75, 16, 1)
        assert fd.canFdTxConfig == etas.TX_CAN_AND_CANFD_FRAMES
        assert fd.canFdRxConfig.canRxMode == etas.RX_CAN_FRAMES_AS_CAN_MESSAGES
        assert fd.canFdRxConfig.canFdRxMode == etas.RX_CANFD_FRAMES_AS_CANFD_MESSAGES
        assert bus.protocol == can.CanProtocol.CAN_FD
    finally:
        bus.shutdown()


def test_can_fd_is_refused_on_a_controller_without_it_and_everything_is_released(boa):
    with pytest.raises(CanInitializationError, match='does not support CAN FD'):
        etas.EtasBus(CHANNEL, fd=True)
    assert 'OCI_OpenCANController' not in boa.calls
    assert _released(boa) == ['OCI_CloseCANController', 'OCI_DestroyCANController', 'CSI_DestroyProtocolTree']


def test_a_data_bit_rate_above_the_controller_maximum_is_refused(boa):
    boa.capabilities.update(canFDSupport=etas.CANFD_SUPPORT, canFDMaxDataRate=2_000_000)
    with pytest.raises(CanInitializationError, match='above the controller maximum of 2000000'):
        etas.EtasBus(CHANNEL, fd=True, data_bitrate=5_000_000)


def test_an_unsupported_can_fd_receive_mode_is_named(boa):
    boa.capabilities.update(canFDSupport=etas.CANFD_SUPPORT, canFDRxConfig_CANFDMode=8)  # Only "with padding"
    with pytest.raises(CanInitializationError, match='receiving CAN FD frames as CAN FD messages'):
        etas.EtasBus(CHANNEL, fd=True)


def test_a_refused_open_reports_the_driver_text_and_releases_the_controller(boa):
    boa.open_result = 0x80004001
    boa.error_texts[0x80004001] = 'Parameter out of range: BTL_Cycles'
    with pytest.raises(CanInitializationError) as raised:
        etas.EtasBus(CHANNEL, bitrate=500_000)
    message = str(raised.value)
    assert 'classic CAN mode at 500000 bit/s' in message
    assert '0x80004001: Parameter out of range: BTL_Cycles' in message
    assert _released(boa) == ['OCI_CloseCANController', 'OCI_DestroyCANController', 'CSI_DestroyProtocolTree']


def test_an_adapted_configuration_is_accepted(boa):
    boa.open_result = etas.WARN_PARAM_ADAPTED
    etas.EtasBus(CHANNEL).shutdown()
    assert 'OCI_CreateCANRxQueue' in boa.calls


def test_a_controller_that_does_not_report_capabilities_still_opens(boa):
    boa.capabilities_error = 0x80000001
    bus = etas.EtasBus(CHANNEL)
    try:
        assert bus.capabilities is None
        assert boa.configuration.samplesPerBit == etas.THREE_SAMPLES_PER_BIT  # As python-can always did
    finally:
        bus.shutdown()


def test_a_failure_after_the_queues_releases_them_too(boa, monkeypatch):
    def fail(*arguments):
        raise RuntimeError('timer')

    monkeypatch.setattr(etas.EtasBus, '_start_clock', fail)
    with pytest.raises(RuntimeError):
        etas.EtasBus(CHANNEL)
    assert _released(boa) == RELEASE


def test_shutting_down_twice_releases_once(boa):
    bus = etas.EtasBus(CHANNEL)
    bus.shutdown()
    bus.shutdown()
    assert _released(boa) == RELEASE


def test_frames_go_through_python_cans_code(boa):
    bus = etas.EtasBus(CHANNEL)
    try:
        bus.send(can.Message(arbitration_id=0x321, data=b'\x01\x02', is_extended_id=False))
        boa_module = sys.modules['can.interfaces.etas.boa']
        assert boa.sent == [(boa_module.OCI_CAN_TX_MESSAGE.value, 0x321, b'\x01\x02' + bytes(6))]
        boa.received.append((0x456, b'\xaa\xbb\xcc', 6_000_000))
        message = bus.recv(timeout=0)
        assert (message.arbitration_id, bytes(message.data)) == (0x456, b'\xaa\xbb\xcc')
        assert message.timestamp == pytest.approx(bus.timeOffset + 6.0)
    finally:
        bus.shutdown()


def _tree(module, nodes):
    """A BOA device tree from (name, children) pairs; the nodes are kept alive by the returned list."""
    keep = []

    def build(entries):
        first = previous = None
        for name, children in entries:
            node = module.CSI_Tree()
            keep.append(node)
            node.item.uriName = name.encode()
            if children:
                node.child = ctypes.pointer(build(children))
            if previous is None:
                first = node
            else:
                previous.sibling = ctypes.pointer(node)
            previous = node
        return first

    return build(nodes), keep


def test_detection_lists_the_can_channels_not_a_device_named_like_one(boa):
    # The reporter's tree of issue #7: a device named SuperCAN:… held python-can's detection at the device node
    module = sys.modules['can.interfaces.etas.boa']
    boa.tree, _keep = _tree(
        module,
        [
            ('VIRTUAL:VXL', [('CANCARD:100', [('CAN:1', []), ('CAN:2', [])])]),
            ('USB', [('SuperCAN:3c04469d', [('CAN:0', []), ('CAN:1', [])])]),
        ],
    )
    assert [config['channel'] for config in etas.EtasBus._detect_available_configs()] == [
        'ETAS://VIRTUAL:VXL/CANCARD:100/CAN:1',
        'ETAS://VIRTUAL:VXL/CANCARD:100/CAN:2',
        'ETAS://USB/SuperCAN:3c04469d/CAN:0',
        'ETAS://USB/SuperCAN:3c04469d/CAN:1',
    ]
    assert boa.calls[-1] == 'CSI_DestroyProtocolTree'


def test_detection_without_devices_finds_nothing(boa):
    assert etas.EtasBus._detect_available_configs() == []
