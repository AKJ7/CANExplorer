import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, QObject, pyqtProperty

from can_explorer.core.app import plugins
from can_explorer.gui.application_metadata import ApplicationMetadata
from can_explorer.gui.connection_manager import ConnectionManager
from can_explorer.gui.help import HelpController
from can_explorer.gui.plugins import PluginsController
from can_explorer.main_application import create_qml_engine


class FakeEntryPoint:
    def __init__(self, name, target):
        self.name, self.value, self.dist, self._target = name, f'tests:{name}', None, target

    def load(self):
        return self._target


class Counter(QObject):
    @pyqtProperty(int, constant=True)
    def count(self):
        return 42


class ViewPlugin(plugins.Plugin):
    version = '1.0'
    description = 'A view, a broken view, an action'

    def __init__(self, name, tmp_path):
        self.name = name
        self.tmp_path = tmp_path
        self.triggered = 0

    def register(self, ctx):
        good = self.tmp_path / 'Good.qml'
        good.write_text(
            'import QtQuick 2.15\nimport QtQuick.Controls 2.15\nimport CanExplorer 1.0\n'
            'Item {\n    objectName: "pluginGoodView"\n    property var controller: null\n'
            '    property int shown: controller ? controller.count : -1\n'
            '    Label { text: "Count " + parent.shown; color: Theme.text }\n}\n'
        )
        broken = self.tmp_path / 'Broken.qml'
        broken.write_text('import QtQuick 2.15\nItem { this is not QML\n')
        ctx.add_view('good', 'Good view', good, controller=Counter)
        ctx.add_view('broken', 'Broken view', broken)
        ctx.add_action('go', 'Go', self.go, shortcut='Ctrl+Alt+G')
        ctx.add_action('fail', 'Fail', self.fail)
        ctx.add_mcp_tool('tool', lambda: {}, description='A tool.')

    def go(self):
        self.triggered += 1

    def fail(self):
        raise ValueError('no')


@pytest.fixture
def manager(tmp_path):
    plugin = ViewPlugin('viewer', tmp_path)
    manager = plugins.PluginManager(
        plugins.PluginConfig(tmp_path / 'plugins.json'),
        entry_points=[FakeEntryPoint('viewer', plugin)],
        local_dir=tmp_path / 'plugins',
        data_root=tmp_path / 'data',
    )
    manager.discover()
    manager.load_enabled()
    previous = plugins._manager
    plugins.set_manager(manager)
    yield manager
    for record in manager.records.values():
        manager.unload(record, 'test over')
    manager.close()
    plugins.set_manager(previous)


def test_controller_lists_enables_and_disables(manager, qapp):
    controller = PluginsController(parent=qapp)
    (entry,) = controller.plugins
    assert entry['name'] == 'viewer' and entry['state'] == 'disabled' and not entry['enabled']
    assert controller.views == [] and controller.actions == []
    assert controller.set_enabled('viewer', True) == ''
    assert [view['key'] for view in controller.views] == ['viewer:good', 'viewer:broken']
    assert controller.views[0]['url'].startswith('file://')
    assert [action['key'] for action in controller.actions] == ['viewer:go', 'viewer:fail']
    assert controller.trigger_action('viewer:go') == ''
    assert manager.records['viewer'].plugin.triggered == 1
    assert controller.trigger_action('viewer:fail') == 'Fail: ValueError: no'
    assert 'action Fail: ValueError: no' in controller.plugins[0]['errors']
    assert isinstance(controller.controller_for('viewer:good'), Counter)
    assert controller.controller_for('viewer:good') is controller.controller_for('viewer:good')  # Built once
    assert controller.controller_for('viewer:broken') is None  # No controller
    controller.set_expose_mcp('viewer', True)
    assert controller.plugins[0]['expose_mcp']
    controller.set_require_signature(True)
    assert controller.require_signature
    assert controller.set_enabled('viewer', False) == ''
    assert controller.views == [] and controller.trigger_action('viewer:go').startswith('The action')
    assert controller.set_enabled('nothing', True) == "No plugin 'nothing'"
    controller.deleteLater()


def test_install_wheel_reports_errors(manager, qapp, tmp_path):
    from PyQt6.QtCore import QUrl

    controller = PluginsController(parent=qapp)
    assert 'not a wheel' in controller.install_wheel(QUrl.fromLocalFile(str(tmp_path / 'x.zip')))
    controller.deleteLater()


def find_item(engine, name):
    """An item by objectName in the window's visual tree (Repeater delegates are not QObject children)."""
    from PyQt6 import sip
    from PyQt6.QtQuick import QQuickWindow

    stack = [sip.cast(engine.rootObjects()[0], QQuickWindow).contentItem()]
    while stack:
        item = stack.pop()
        if item.objectName() == name:
            return item
        stack.extend(item.childItems())
    return None


@pytest.fixture
def window(qapp, manager):
    warnings = []
    connections = ConnectionManager(parent=qapp)
    controller = PluginsController(parent=qapp)
    engine = create_qml_engine(
        {
            'metadata': ApplicationMetadata(parent=qapp),
            'connectionManager': connections,
            'helpController': HelpController(parent=qapp),
            'pluginsController': controller,
        },
        lambda errors: warnings.extend(error.toString() for error in errors),
    )
    yield engine, controller, warnings
    for root in engine.rootObjects():
        root.deleteLater()
    engine.deleteLater()
    connections.deleteLater()
    controller.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


def test_plugin_views_in_the_window(window, manager, qtbot):
    engine, controller, warnings = window
    root = engine.rootObjects()[0]
    controller.set_enabled('viewer', True)
    qtbot.wait(50)
    root.setProperty('tool', 'plugin:viewer:good')
    qtbot.waitUntil(lambda: find_item(engine, 'pluginGoodView') is not None, timeout=5000)
    assert find_item(engine, 'pluginGoodView').property('shown') == 42  # The controller was set
    root.setProperty('tool', 'plugin:viewer:broken')
    qtbot.waitUntil(lambda: bool(manager.records['viewer'].errors), timeout=5000)
    assert "view 'Broken view'" in manager.records['viewer'].errors[0]
    root.setProperty('tool', 'plugin:viewer:good')  # The other view still works
    qtbot.wait(20)
    assert find_item(engine, 'pluginGoodView').isVisible()
    commands = root.paletteCommands().toVariant()
    titles = [(command['category'], command['title']) for command in commands]
    assert ('Plugin', 'Go') in titles and ('Tool', 'Good view') in titles and ('Command', 'Plugins…') in titles
    controller.set_enabled('viewer', False)  # The page goes away and the window leaves it
    qtbot.waitUntil(lambda: root.property('tool') == '', timeout=5000)
    assert [w for w in warnings if 'Broken.qml' not in w] == []


def test_plugins_dialog_opens(window, qtbot):
    engine, controller, warnings = window
    root = engine.rootObjects()[0]
    dialog = next(o for o in root.findChildren(QObject) if o.metaObject().className().startswith('PluginsDialog'))
    dialog.open()
    qtbot.wait(50)
    controller.set_enabled('viewer', True)  # Re-renders the card with contributions and the MCP switch
    qtbot.wait(50)
    dialog.close()
    assert warnings == []
