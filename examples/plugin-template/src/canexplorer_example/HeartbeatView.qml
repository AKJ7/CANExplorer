import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0

// A plugin view: imports CanExplorer and uses Theme, so it follows the theme switch. CanExplorer sets `controller`.
Item {
    id: root
    property var controller: null

    ColumnLayout {
        anchors.left: parent.left
        anchors.top: parent.top
        spacing: Theme.spacing

        Label {
            text: qsTr("Example heartbeats received: %1").arg(root.controller ? root.controller.heartbeats : 0)
            color: Theme.text
            font.pixelSize: 18
        }
        Label {
            text: root.controller && root.controller.last_node !== ""
                ? qsTr("Last node: %1").arg(root.controller.last_node) : qsTr("No heartbeat yet (identifier 0x7F0)")
            color: Theme.muted
        }
        Button {
            text: qsTr("Reset")
            enabled: root.controller !== null
            onClicked: root.controller.reset()
        }
    }
}
