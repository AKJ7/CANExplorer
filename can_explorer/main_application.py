import logging
import os

from PyQt6.QtQml import (
    QQmlApplicationEngine,
    QQmlError,
)
from PyQt6.QtCore import (
    QObject,
    qInstallMessageHandler,
    QtMsgType,
    QMessageLogContext,
)
from can_explorer.sys.log_handler import get_logger
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QApplication
from typing import Callable, Dict, List
import signal
import sys
from can_explorer.util.gui import get_res_path
from can_explorer.core.app import plugins
from can_explorer.gui.translations import TranslationManager
from can_explorer.gui.application_metadata import ApplicationMetadata
from can_explorer.gui.connection_manager import ConnectionManager
from can_explorer.gui.help import HelpController
from can_explorer.gui.plugins import PluginsController
from can_explorer.gui.file_picker import FilePicker
from can_explorer.gui.qml_network import QmlNetworkFactory
from can_explorer.desktop import desktop_file_name
from can_explorer.gui.signal_plot import register_qml_types
from can_explorer.gui.state_tracker import register_qml_types as register_state_tracker
from can_explorer.gui.bit_raster import register_bit_raster
from can_explorer.gui.python_highlighter import register_python_highlighter

logger = get_logger(__name__)


APP_ICON = 'CanExplorer/images/logo.png'  # Generated from docs/assets/logo.svg by tools/make_icons.py


def _preload_multimedia() -> None:
    """Load Qt Multimedia on this (the main) thread, before QML imports it on its loader thread.

    Loading it may log a message (e.g. without a PulseAudio server). Logged on the loader thread, the message reaches
    the Python message handler there, which waits for the GIL: held by the main thread when Python triggered the
    load (setting a page), which itself waits for the loader thread. A deadlock.
    """
    try:
        import PyQt6.QtMultimedia  # noqa: F401
    except ImportError:  # No multimedia backend (e.g. libpulse missing): only the video view is unavailable
        pass


def create_qml_engine(
    context: Dict[str, QObject], on_warnings: Callable[[List[QQmlError]], None]
) -> QQmlApplicationEngine:
    """Load the main window with the given context properties (e.g. {'metadata': ...})."""
    # Controls drawn with the theme colours on every platform (the native styles cannot be recoloured)
    os.environ.setdefault('QT_QUICK_CONTROLS_STYLE', 'CanExplorerStyle')  # can_explorer/gui/qt/CanExplorerStyle
    register_qml_types()
    register_state_tracker()
    register_bit_raster()
    register_python_highlighter()
    _preload_multimedia()
    engine = QQmlApplicationEngine()
    # Map tiles: an identifying User-Agent and a disk cache; kept alive with the engine
    engine.network_factory = QmlNetworkFactory()
    engine.setNetworkAccessManagerFactory(engine.network_factory)
    engine.setOutputWarningsToStandardError(False)
    engine.warnings.connect(on_warnings)
    engine.addImportPath(str(get_res_path('.')))
    # Backs the FileChooser QML type (Qt Quick's FileDialog can crash, see gui/file_picker.py)
    engine.rootContext().setContextProperty('filePicker', FilePicker(parent=engine))
    # The plugin views, actions and dialog (gui/plugins.py); replaced by the application's own in `context`
    engine.rootContext().setContextProperty('pluginsController', PluginsController(parent=engine))
    for name, value in context.items():
        engine.rootContext().setContextProperty(name, value)
    engine.load(str(get_res_path('main_window.qml')))
    return engine


class MainApplication(QApplication):
    def __init__(self):
        super().__init__(sys.argv)
        self.setOrganizationName('AKJ7')
        self.setApplicationName('CANExplorer')
        self.setWindowIcon(QIcon(str(get_res_path(APP_ICON))))
        self.setDesktopFileName(desktop_file_name())  # Lets Linux desktops match the window to its desktop entry
        self.metadata = ApplicationMetadata(parent=self)
        self.connection_manager = ConnectionManager(parent=self)
        self.help = HelpController(parent=self)
        self.plugins = PluginsController(parent=self)  # Plugins were loaded before (can_explorer/__main__.py)
        qInstallMessageHandler(self._message_handler)
        # Installed before the window is loaded, so its texts are translated from the start
        self.translations = TranslationManager(self)
        app_state = self.connection_manager.app_state
        self.translations.set_language(app_state.language)
        app_state.language_changed.connect(self._language_changed)
        plugins.TRANSLATION_SETS.on_change(self._plugin_translations_changed)  # Held weakly
        self._qml_engine = create_qml_engine(
            {
                'metadata': self.metadata,
                'connectionManager': self.connection_manager,
                'helpController': self.help,
                'pluginsController': self.plugins,
            },
            self._on_qml_warnings,
        )
        self._qml_engine.quit.connect(self.quit)
        self.connection_manager.updates.check_at_startup()
        signal.signal(signal.SIGINT, signal.SIG_DFL)

    def _language_changed(self) -> None:
        language = self.translations.set_language(self.connection_manager.app_state.language)
        self._qml_engine.retranslate()  # Re-evaluates every qsTr binding: the window changes language at once
        logger.info(f'Interface language: {language}')

    def _plugin_translations_changed(self) -> None:
        self.translations.reload_plugins()
        self._qml_engine.retranslate()

    @staticmethod
    def _on_qml_warnings(warnings: List[QQmlError]) -> None:
        for warning in warnings:
            logger.warning(f'Qml Warning: {warning.toString()}')

    @staticmethod
    def _message_handler(mode: QtMsgType, context: QMessageLogContext, message: str):
        log_level = {
            QtMsgType.QtDebugMsg: logging.DEBUG,
            QtMsgType.QtInfoMsg: logging.INFO,
            QtMsgType.QtWarningMsg: logging.WARNING,
            QtMsgType.QtCriticalMsg: logging.CRITICAL,
            QtMsgType.QtFatalMsg: logging.FATAL,
        }.get(mode, logging.CRITICAL)
        prefix = 'System error' if context.file is None else f'{context.file}({context.line})'
        logger.log(log_level, f'[QML] {prefix} : {message}')
