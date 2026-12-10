"""ETAS interfaces (ES581, ES582, ES584, ES891, … and the other devices of ETAS BOA, the Basic Open API) as python-can
interface 'etas' (class EtasBus). It replaces python-can's own 'etas' backend under the same name, so saved
connections, scripts and configurations keep working.

It uses python-can's ctypes binding of BOA (can.interfaces.etas.boa) and python-can's own receive, send and filter
code, and opens the controller and detects channels differently. python-can's backend:

- always asks for three samples per bit, also in CAN FD mode, where controllers sample once; a driver that does not
  adapt the setting refuses to open the channel in CAN FD mode;
- does not release the controller when opening it fails: BOA keeps a controller's resources locked until it is
  destroyed, so after one failed attempt (say, in CAN FD mode) the channel stayed held by the process;
- reports a failure as a bare error code;
- ignores the filters given to the bus;
- in detection, takes any URI containing 'CAN:' for a channel, so a device whose name contains it (SuperCAN:…) was
  listed itself instead of its CAN:0, CAN:1, ….

This backend reads the controller's capabilities (OCI_GetCANControllerCapabilities) before opening it, picks a
sampling mode the controller supports, refuses CAN FD (or a data bit rate above its maximum) with a clear message
when the controller says it cannot, releases everything when opening fails, and adds the driver's own description
of an error code (OCI_GetError). The values used come from ETAS's BOA headers (ocican.h, ocicanio.h, ocicanfd.h,
ocierror.h, as published with BUSMASTER). The bit timing python-can fixed (sample point 80 %, 10 time quanta per bit,
SJW 1, for both phases) is the default and can be changed with arguments.

The channel is a BOA URI such as ETAS://USB/ES582.1:12345/CAN:1, as Detect lists it. Windows only, with ETAS BOA
installed (it comes with the ETAS device drivers).
"""

import ctypes
import importlib
import logging
import time
from typing import Any, Dict, List, Optional

import can
from can.exceptions import CanInitializationError, CanInterfaceNotImplementedError

logger = logging.getLogger(__name__)

BOA_MODULE = 'can.interfaces.etas.boa'
BOA_VERSION = (1, 4, 0, 0)  # OCI_CAN API version python-can asks for (CAN FD needs 1.3 or later)
WARN_PARAM_ADAPTED = 0x40004000  # OCI_WARN_PARAM_ADAPTED: the driver adapted a parameter; the controller is open
ERROR_TEXT_SIZE = 500

# OCI_CANConfiguration.samplesPerBit and OCI_CANControllerCapabilities.samplesPerBit (flags OR-ed together)
ONE_SAMPLE_PER_BIT = 1
THREE_SAMPLES_PER_BIT = 2
# OCI_CANControllerCapabilities.canFDSupport
CANFD_SUPPORT = 1 << 0
# CAN FD receive and transmit modes, as python-can configures them; the capabilities list the supported ones (flags)
RX_CAN_FRAMES_AS_CAN_MESSAGES = 2  # OCI_CAN_RXMODE_CAN_FRAMES_USING_CAN_MESSAGE
RX_CANFD_FRAMES_AS_CANFD_MESSAGES = 4  # OCI_CANFDRXMODE_CANFD_FRAMES_USING_CANFD_MESSAGE
TX_CAN_AND_CANFD_FRAMES = 4  # OCI_CANFDTX_USE_CAN_AND_CANFD_FRAMES
CAN_NODE = b'CAN:'  # BOA names a CAN controller node CAN:<n>


def load_boa():
    """python-can's BOA binding, which loads the BOA libraries when imported."""
    try:
        return importlib.import_module(BOA_MODULE)
    except Exception as e:  # AttributeError (no ctypes.windll off Windows), OSError (BOA not installed), …
        raise CanInterfaceNotImplementedError(
            f'ETAS BOA is not available (it comes with the ETAS device drivers, Windows only): {e!r}'
        ) from e


def _python_can_bus():
    """python-can's own EtasBus, whose receive, send and filter code this backend reuses."""
    return importlib.import_module('can.interfaces.etas').EtasBus


def sampling_mode(capabilities, fd: bool) -> int:
    """Three samples per bit for classic CAN where the controller offers it or does not say (python-can's choice),
    otherwise one."""
    offered = capabilities.samplesPerBit
    if not fd and (offered & THREE_SAMPLES_PER_BIT or not offered):
        return THREE_SAMPLES_PER_BIT
    return ONE_SAMPLE_PER_BIT


def check_fd_support(capabilities, channel: str, data_bitrate: int) -> None:
    """Raise when the controller says it cannot run CAN FD as configured."""
    if not capabilities.canFDSupport & CANFD_SUPPORT:
        raise CanInitializationError(f'{channel}: the controller does not support CAN FD; open it without FD')
    maximum = capabilities.canFDMaxDataRate
    if maximum and data_bitrate > maximum:
        raise CanInitializationError(
            f'{channel}: data bit rate {data_bitrate} bit/s is above the controller maximum of {maximum} bit/s'
        )
    missing = [
        name
        for name, supported, needed in (
            (
                'receiving classic frames as CAN messages',
                capabilities.canFDRxConfig_CANMode,
                RX_CAN_FRAMES_AS_CAN_MESSAGES,
            ),
            (
                'receiving CAN FD frames as CAN FD messages',
                capabilities.canFDRxConfig_CANFDMode,
                RX_CANFD_FRAMES_AS_CANFD_MESSAGES,
            ),
            ('sending classic and CAN FD frames', capabilities.canFDTxConfig_Mode, TX_CAN_AND_CANFD_FRAMES),
        )
        if supported and not supported & needed  # 0: not reported, left to the driver
    ]
    if missing:
        raise CanInitializationError(f'{channel}: the controller does not offer {", ".join(missing)} in CAN FD mode')


def describe_capabilities(capabilities) -> str:
    """One line for the log."""
    fd = 'CAN FD' if capabilities.canFDSupport & CANFD_SUPPORT else 'no CAN FD'
    if capabilities.canFDSupport & CANFD_SUPPORT and capabilities.canFDMaxDataRate:
        fd += f' up to {capabilities.canFDMaxDataRate} bit/s'
    return f'samples per bit 0x{capabilities.samplesPerBit:X}, {fd}'


class EtasBus(can.BusABC):
    def __init__(
        self,
        channel: str,
        can_filters: Optional[can.typechecking.CanFilters] = None,
        receive_own_messages: bool = False,
        bitrate: int = 500_000,
        fd: bool = False,
        data_bitrate: int = 2_000_000,
        sample_point: int = 80,
        btl_cycles: int = 10,
        sjw: int = 1,
        data_sample_point: int = 80,
        data_btl_cycles: int = 10,
        data_sjw: int = 1,
        **kwargs: Any,
    ):
        """`sample_point` in percent, `btl_cycles` the time quanta per bit, `sjw` the synchronisation jump width,
        in quanta; the `data_` ones for the CAN FD data phase."""
        self._boa = boa = load_boa()
        self._python_can = _python_can_bus()
        self.tree = None
        self.ctrl = None
        self.rxQueue = None
        self.txQueue = None
        self._oci_filters = None
        self.receive_own_messages = receive_own_messages
        self._can_protocol = can.CanProtocol.CAN_FD if fd else can.CanProtocol.CAN_20
        self.channel_info = channel
        self.capabilities = None
        try:
            self._create(channel)
            self.capabilities = self._read_capabilities()
            if self.capabilities is not None:
                logger.info(f'{channel}: {describe_capabilities(self.capabilities)}')
                if fd:
                    check_fd_support(self.capabilities, channel, data_bitrate)
            configuration = boa.OCI_CANConfiguration()
            configuration.baudrate = bitrate
            configuration.samplePoint = sample_point
            configuration.samplesPerBit = (
                sampling_mode(self.capabilities, fd)
                if self.capabilities is not None
                else (ONE_SAMPLE_PER_BIT if fd else THREE_SAMPLES_PER_BIT)
            )
            configuration.BTL_Cycles = btl_cycles
            configuration.SJW = sjw
            configuration.syncEdge = boa.OCI_CAN_SINGLE_SYNC_EDGE
            configuration.physicalMedia = boa.OCI_CAN_MEDIA_HIGH_SPEED
            configuration.selfReceptionMode = (
                boa.OCI_SELF_RECEPTION_ON if receive_own_messages else boa.OCI_SELF_RECEPTION_OFF
            )
            configuration.busParticipationMode = boa.OCI_BUSMODE_ACTIVE
            if fd:
                configuration.canFDEnabled = True
                fd_configuration = configuration.canFDConfig
                fd_configuration.dataBitRate = data_bitrate
                fd_configuration.dataSamplePoint = data_sample_point
                fd_configuration.dataBTL_Cycles = data_btl_cycles
                fd_configuration.dataSJW = data_sjw
                fd_configuration.flags = 0
                fd_configuration.canFdTxConfig = TX_CAN_AND_CANFD_FRAMES
                fd_configuration.canFdRxConfig.canRxMode = RX_CAN_FRAMES_AS_CAN_MESSAGES
                fd_configuration.canFdRxConfig.canFdRxMode = RX_CANFD_FRAMES_AS_CANFD_MESSAGES
            self._open(channel, configuration)
            self._create_queues()
            self._start_clock()
            super().__init__(channel=channel, can_filters=can_filters, **kwargs)  # Applies the filters
        except BaseException:
            self._release()
            raise

    # Opening

    def _create(self, channel: str) -> None:
        boa = self._boa
        self.tree = ctypes.POINTER(boa.CSI_Tree)()
        boa.CSI_CreateProtocolTree(
            ctypes.c_char_p(b''), boa.CSI_NodeRange(boa.CSI_NODE_MIN, boa.CSI_NODE_MAX), ctypes.byref(self.tree)
        )
        controller = boa.OCI_ControllerHandle()
        try:
            boa.OCI_CreateCANControllerNoSearch(
                channel.encode(), ctypes.byref(boa.BOA_Version(*BOA_VERSION)), self.tree, ctypes.byref(controller)
            )
        except can.CanError as e:
            raise CanInitializationError(
                f'{channel}: no such ETAS controller, or it cannot be used ({e}); is another program using it?'
            ) from e
        self.ctrl = controller

    def _read_capabilities(self):
        """The controller's capabilities, or None when the driver does not report them."""
        capabilities = self._boa.OCI_CANControllerCapabilities()
        try:
            self._boa.OCI_GetCANControllerCapabilities(self.ctrl, ctypes.byref(capabilities))
        except can.CanError as e:
            logger.warning(f'{self.channel_info}: the controller does not report its capabilities: {e}')
            return None
        return capabilities

    def _open(self, channel: str, configuration) -> None:
        boa = self._boa
        properties = boa.OCI_CANControllerProperties()
        properties.mode = boa.OCI_CONTROLLER_MODE_RUNNING
        code = boa.OCI_OpenCANController(self.ctrl, ctypes.byref(configuration), ctypes.byref(properties))
        if code == WARN_PARAM_ADAPTED:
            logger.warning(f'{channel}: the driver adapted the configuration ({self.error_text(code)})')
        elif code != 0:
            mode = 'CAN FD' if configuration.canFDEnabled else 'classic CAN'
            raise CanInitializationError(
                f'{channel}: opening the controller in {mode} mode at {configuration.baudrate} bit/s'
                + (f' / {configuration.canFDConfig.dataBitRate} bit/s' if configuration.canFDEnabled else '')
                + f' failed with error 0x{code:X}: {self.error_text(code)}'
            )

    def _create_queues(self) -> None:
        boa = self._boa
        receive = boa.OCI_CANRxQueueConfiguration()
        receive.onFrame.function = ctypes.cast(None, boa.OCI_CANRxCallbackFunctionSingleMsg)
        receive.onFrame.userData = None
        receive.onEvent.function = ctypes.cast(None, boa.OCI_CANRxCallbackFunctionSingleMsg)
        receive.onEvent.userData = None
        receive.selfReceptionMode = (
            boa.OCI_SELF_RECEPTION_ON if self.receive_own_messages else boa.OCI_SELF_RECEPTION_OFF
        )
        rx_queue = boa.OCI_QueueHandle()
        boa.OCI_CreateCANRxQueue(self.ctrl, ctypes.byref(receive), ctypes.byref(rx_queue))
        self.rxQueue = rx_queue
        transmit = boa.OCI_CANTxQueueConfiguration()
        transmit.reserved = 0
        tx_queue = boa.OCI_QueueHandle()
        boa.OCI_CreateCANTxQueue(self.ctrl, ctypes.byref(transmit), ctypes.byref(tx_queue))
        self.txQueue = tx_queue

    def _start_clock(self) -> None:
        """Hardware timestamps count from the device's power-up: the offset that makes them times since the epoch."""
        boa = self._boa
        timer = boa.OCI_TimerCapabilities()
        boa.OCI_GetTimerCapabilities(self.ctrl, ctypes.byref(timer))
        self.tickFrequency = timer.tickFrequency
        now = boa.OCI_Time()
        boa.OCI_GetTimerValue(self.ctrl, ctypes.byref(now))
        self.timeOffset = time.time() - float(now.value) / self.tickFrequency

    def error_text(self, code: int) -> str:
        """The driver's description of an error code, or '' when it has none."""
        if self.ctrl is None:
            return ''
        text = ctypes.create_string_buffer(ERROR_TEXT_SIZE)
        try:
            self._boa.OCI_GetError(self.ctrl, code, text, ERROR_TEXT_SIZE)
        except Exception:  # noqa: BLE001 - a missing description must not hide the error itself
            return ''
        return text.value.decode('utf-8', errors='replace')

    # Reading and writing: python-can's code, on the same attributes

    def _recv_internal(self, timeout: Optional[float]):
        return self._python_can._recv_internal(self, timeout)

    def send(self, msg: can.Message, timeout: Optional[float] = None) -> None:
        self._python_can.send(self, msg, timeout)

    def _apply_filters(self, filters: Optional[can.typechecking.CanFilters]) -> None:
        self._python_can._apply_filters(self, filters)

    def flush_tx_buffer(self) -> None:
        self._python_can.flush_tx_buffer(self)

    @property
    def state(self) -> can.BusState:
        return self._python_can.state.fget(self)

    @state.setter
    def state(self, new_state: can.BusState) -> None:
        raise NotImplementedError('BOA cannot change the bus participation of an open controller')

    # Closing

    def shutdown(self) -> None:
        super().shutdown()
        self._release()

    def _release(self) -> None:
        """Destroy whatever was created, in reverse order, each step on its own: BOA keeps a controller locked until
        it is destroyed, so a failure in one step must not leave the others."""
        boa = self._boa
        steps = []
        if self.txQueue is not None:
            steps.append(('the transmit queue', boa.OCI_DestroyCANTxQueue, (self.txQueue,)))
        if self.rxQueue is not None:
            steps.append(('the receive queue', boa.OCI_DestroyCANRxQueue, (self.rxQueue,)))
        if self.ctrl is not None:
            steps.append(('the controller', boa.OCI_CloseCANController, (self.ctrl,)))
            steps.append(('the controller', boa.OCI_DestroyCANController, (self.ctrl,)))
        if self.tree is not None:
            steps.append(('the protocol tree', boa.CSI_DestroyProtocolTree, (self.tree,)))
        self.txQueue = self.rxQueue = self.ctrl = self.tree = None
        for what, function, arguments in steps:
            try:
                function(*arguments)
            except Exception as e:  # noqa: BLE001 - e.g. closing a controller that never opened
                logger.debug(f'{self.channel_info}: releasing {what}: {e}')

    # Detection

    @staticmethod
    def _detect_available_configs() -> List[Dict[str, Any]]:
        """The CAN channels of the BOA device tree. Raises CanInterfaceNotImplementedError without BOA, which channel
        detection reports as unavailable rather than as an error."""
        boa = load_boa()
        tree = ctypes.POINTER(boa.CSI_Tree)()
        boa.CSI_CreateProtocolTree(
            ctypes.c_char_p(b''), boa.CSI_NodeRange(boa.CSI_NODE_MIN, boa.CSI_NODE_MAX), ctypes.byref(tree)
        )
        try:
            return [{'interface': 'etas', 'channel': uri} for uri in can_channels(tree)]
        finally:
            boa.CSI_DestroyProtocolTree(tree)


def can_channels(tree, prefix: str = 'ETAS:/') -> List[str]:
    """The URIs of the CAN controllers in a BOA device tree: the nodes named CAN:<n>. python-can looked for 'CAN:'
    anywhere in the URI, so a device named, say, SuperCAN:3c04469d was listed instead of its channels."""
    uris = []
    node = tree
    while node:  # A NULL pointer is false
        entry = node.contents
        uri = f'{prefix}/{entry.item.uriName.decode(errors="replace")}'
        if entry.item.uriName.startswith(CAN_NODE):
            uris.append(uri)
        elif entry.child:
            uris.extend(can_channels(entry.child, uri))
        node = entry.sibling
    return uris
