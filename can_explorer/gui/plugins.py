"""The Plugins dialog and the plugin views and actions (core/app/plugins.py holds the logic).

The controller lists every plugin found (state, reason, origin, signature, contributions, errors), enables and
disables them (loaded or withdrawn at once), and builds what the core only describes: the views' controller QObjects
the command palette actions and the trace context-menu actions (run by the connection, which has the frames).
"""

from pathlib import Path
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QObject, QUrl, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QDesktopServices

from can_explorer.core.app import plugins
from can_explorer.sys.log_handler import get_logger

logger = get_logger(__name__)


def _local_path(url: QUrl | str) -> Path:
    url = QUrl(url) if isinstance(url, str) else url
    return Path(url.toLocalFile() if url.isLocalFile() else url.toString())


class PluginsController(QObject):
    changed = pyqtSignal()
    views_changed = pyqtSignal()
    actions_changed = pyqtSignal()
    trace_actions_changed = pyqtSignal()

    def __init__(self, manager: Optional[plugins.PluginManager] = None, parent: Optional[QObject] = None):
        super().__init__(parent)
        self._manager = manager
        self._controllers: Dict[str, QObject] = {}
        self._observed: Optional[plugins.PluginManager] = None
        plugins.VIEWS.on_change(self._views_changed)  # Held weakly
        plugins.ACTIONS.on_change(self._actions_changed)
        plugins.TRACE_ACTIONS.on_change(self._trace_actions_changed)
        self._observe()

    @property
    def manager(self) -> plugins.PluginManager:
        return self._manager or plugins.manager()

    def _observe(self) -> None:
        if self._observed is not self.manager:
            self._observed = self.manager
            self.manager.on_change(self._manager_changed)

    def _manager_changed(self) -> None:
        try:
            self.changed.emit()
        except RuntimeError:  # Deleted with the window
            pass

    def _views_changed(self) -> None:
        live = set(plugins.VIEWS.names())
        for key in [key for key in self._controllers if key not in live]:
            self._controllers.pop(key).deleteLater()
        self.views_changed.emit()

    def _actions_changed(self) -> None:
        self.actions_changed.emit()

    def _trace_actions_changed(self) -> None:
        self.trace_actions_changed.emit()

    # The dialog

    @pyqtProperty('QVariantList', notify=changed)
    def plugins(self) -> List[Dict[str, Any]]:
        self._observe()
        return self.manager.as_list()

    @pyqtProperty(bool, notify=changed)
    def require_signature(self) -> bool:
        return self.manager.config.require_signature

    @pyqtProperty(str, constant=True)
    def plugin_folder(self) -> str:
        return str(self.manager.local_dir or plugins.config_dir() / 'plugins')

    @pyqtProperty(str, constant=True)
    def api_version(self) -> str:
        return plugins.API_VERSION

    @pyqtSlot(str, bool, result=str)
    def set_enabled(self, name: str, enabled: bool) -> str:
        """Enable (load now) or disable (withdraw now). Returns the reason when it did not load, else ''."""
        try:
            record = self.manager.set_enabled(name, enabled)
        except plugins.PluginError as e:
            return str(e)
        return record.reason if enabled and record.state != plugins.LOADED else ''

    @pyqtSlot(str, bool)
    def set_expose_mcp(self, name: str, expose: bool) -> None:
        try:
            self.manager.set_expose_mcp(name, expose)
        except plugins.PluginError as e:
            logger.error(str(e))

    @pyqtSlot(bool)
    def set_require_signature(self, required: bool) -> None:
        self.manager.set_require_signature(required)

    @pyqtSlot()
    def open_plugin_folder(self) -> None:
        folder = Path(self.plugin_folder)
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    @pyqtSlot(QUrl, result=str)
    def install_wheel(self, url: QUrl) -> str:
        """Install a pure-Python plugin wheel into the user plugin site-packages (for packaged builds) and discover
        it. Returns a message for the user."""
        target = plugins.site_packages_dir(self.manager.local_dir.parent if self.manager.local_dir else None)
        try:
            distribution = plugins.install_wheel(_local_path(url), target)
        except plugins.PluginError as e:
            return str(e)
        plugins.add_site_packages(target)
        self.manager.discover()
        return f'Installed {distribution}: enable it in the list'

    # Views and actions

    @pyqtProperty('QVariantList', notify=views_changed)
    def views(self) -> List[Dict[str, str]]:
        return [
            {
                'key': view.key,
                'title': view.title,
                'icon': view.icon,
                'url': QUrl.fromLocalFile(str(view.qml)).toString(),
                'plugin': view.plugin,
            }
            for _key, view in plugins.VIEWS.items()
        ]

    @pyqtSlot(str, result=QObject)
    def controller_for(self, key: str) -> Optional[QObject]:
        """The view's controller, built once with the plugin's factory (None without one, or when it fails)."""
        if key in self._controllers:
            return self._controllers[key]
        view = plugins.VIEWS.get(key)
        if view is None or view.controller is None:
            return None
        try:
            controller = view.controller()
        except Exception as e:  # noqa: BLE001
            self._record_error(view.plugin, f'view {view.title!r}: controller failed: {type(e).__name__}: {e}')
            return None
        if not isinstance(controller, QObject):
            self._record_error(view.plugin, f'view {view.title!r}: controller is not a QObject')
            return None
        controller.setParent(self)
        self._controllers[key] = controller
        return controller

    @pyqtSlot(str, str)
    def view_failed(self, key: str, error: str) -> None:
        """A view's QML did not load: recorded on its plugin (the window shows an error page in its place)."""
        view = plugins.VIEWS.get(key)
        if view is not None:
            self._record_error(view.plugin, f'view {view.title!r}: {error}')

    @pyqtProperty('QVariantList', notify=actions_changed)
    def actions(self) -> List[Dict[str, str]]:
        return [
            {'key': action.key, 'title': action.title, 'shortcut': action.shortcut, 'plugin': action.plugin}
            for _key, action in plugins.ACTIONS.items()
        ]

    @pyqtSlot(str, result=str)
    def trigger_action(self, key: str) -> str:
        """Run a plugin action. Returns an error message, or ''."""
        action = plugins.ACTIONS.get(key)
        if action is None:
            return f'The action {key} is gone (its plugin was disabled)'
        try:
            action.callback()
        except Exception as e:  # noqa: BLE001
            error = f'{action.title}: {type(e).__name__}: {e}'
            self._record_error(action.plugin, f'action {error}')
            return error
        return ''

    @pyqtProperty('QVariantList', notify=trace_actions_changed)
    def trace_actions(self) -> List[Dict[str, str]]:
        """The plugins' entries of the trace context menu (run with CanConnection.run_plugin_trace_action)."""
        return [
            {'key': action.key, 'title': action.title, 'plugin': action.plugin}
            for _key, action in plugins.TRACE_ACTIONS.items()
        ]

    def _record_error(self, plugin: str, error: str) -> None:
        record = self.manager.records.get(plugin)
        if record is not None:
            record.record_error(error)
        self.changed.emit()
