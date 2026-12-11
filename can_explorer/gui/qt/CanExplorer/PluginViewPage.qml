import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0

// A view a plugin adds (PluginContext.add_view): its QML file is loaded the first time the page is shown, and its
// controller (if any) is set as the root item's `controller` property. A QML error shows an error page instead and is
// recorded on the plugin, so a broken plugin view never breaks the other views.
Item {
    id: root
    required property var view  // { key, title, icon, url, plugin } from pluginsController.views
    readonly property string pageTitle: view.title
    property string error: ""
    property bool started: false

    function start() {
        if (started)
            return
        started = true
        const component = Qt.createComponent(view.url)
        if (component.status === Component.Error) {
            fail(component.errorString())
            return
        }
        loader.sourceComponent = component
    }

    function fail(text) {
        error = text.trim()
        pluginsController.view_failed(view.key, error)
    }

    onVisibleChanged: if (visible) start()
    Component.onCompleted: if (visible) start()

    Loader {
        id: loader
        anchors.fill: parent
        visible: root.error === ""
        onLoaded: {
            if (item && "controller" in item)
                item.controller = pluginsController.controller_for(root.view.key)
        }
        onStatusChanged: if (status === Loader.Error) root.fail(qsTr("the view could not be created"))
    }

    ColumnLayout {
        visible: root.error !== ""
        anchors.centerIn: parent
        width: Math.min(parent.width, 640)
        spacing: 10

        Label {
            text: qsTr("The view “%1” of plugin %2 could not be loaded").arg(root.view.title).arg(root.view.plugin)
            color: Theme.danger
            font.bold: true
            wrapMode: Text.Wrap
            Layout.fillWidth: true
        }
        Label {
            text: root.error
            color: Theme.muted
            font.family: "monospace"
            wrapMode: Text.Wrap
            Layout.fillWidth: true
        }
        Button {
            text: qsTr("Plugins…")
            onClicked: Actions.plugins.trigger()
        }
    }
}
