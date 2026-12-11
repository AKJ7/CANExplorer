"""The view's controller: a QObject the GUI creates and sets as the view's `controller` property."""

from PyQt6.QtCore import QObject, QTimer, pyqtProperty, pyqtSignal, pyqtSlot


class HeartbeatController(QObject):
    changed = pyqtSignal()

    def __init__(self, plugin, parent=None) -> None:
        super().__init__(parent)
        self._plugin = plugin
        self._seen = -1
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(500)

    def _poll(self) -> None:
        if self._plugin.heartbeats != self._seen:
            self._seen = self._plugin.heartbeats
            self.changed.emit()

    @pyqtProperty(int, notify=changed)
    def heartbeats(self) -> int:
        return self._plugin.heartbeats

    @pyqtProperty(str, notify=changed)
    def last_node(self) -> str:
        return '' if self._plugin.last_node is None else str(self._plugin.last_node)

    @pyqtSlot()
    def reset(self) -> None:
        self._plugin.reset()
        self._poll()
