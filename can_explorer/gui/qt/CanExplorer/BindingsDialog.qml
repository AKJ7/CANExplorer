import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0


// The bindings of a simulation: what feeds what between variables (var:NAME), database signals (Message.Signal) and
// I/O channels (io:ALIAS/CHANNEL), with conversion, live counters and the problems the checks find.
Dialog {
    id: root
    required property var simulation

    title: qsTr("Bindings")
    modal: true
    anchors.centerIn: Overlay.overlay
    width: Math.min(Overlay.overlay ? Overlay.overlay.width - 80 : 900, 980)
    height: Math.min(Overlay.overlay ? Overlay.overlay.height - 80 : 640, 680)
    standardButtons: Dialog.Close

    ColumnLayout {
        anchors.fill: parent
        spacing: 6

        Label {
            text: qsTr("A binding copies its source to its target whenever the source changes, while the simulation runs. "
                       + "Sources and targets: var:NAME, Message.Signal (received / sent), io:ALIAS/CHANNEL (inputs / outputs).")
            color: Theme.muted
            wrapMode: Text.Wrap
            Layout.fillWidth: true
            Layout.maximumWidth: Infinity
        }

        RowLayout {
            Layout.fillWidth: true
            ComboBox {
                id: sourceBox
                editable: true
                model: root.simulation.binding_endpoints
                Layout.fillWidth: true
                Layout.preferredWidth: 220
                ToolTip.visible: hovered
                ToolTip.text: qsTr("Source")
            }
            Label { text: "→" }
            ComboBox {
                id: targetBox
                editable: true
                model: root.simulation.binding_endpoints
                Layout.fillWidth: true
                Layout.preferredWidth: 220
                ToolTip.visible: hovered
                ToolTip.text: qsTr("Target")
            }
            TextField {
                id: scaleField
                placeholderText: qsTr("× 1")
                Layout.preferredWidth: 60
                ToolTip.visible: hovered
                ToolTip.text: qsTr("Scale")
            }
            TextField {
                id: offsetField
                placeholderText: qsTr("+ 0")
                Layout.preferredWidth: 60
                ToolTip.visible: hovered
                ToolTip.text: qsTr("Offset")
            }
            TextField {
                id: tableField
                placeholderText: qsTr("table x:y, …")
                Layout.preferredWidth: 130
                ToolTip.visible: hovered
                ToolTip.text: qsTr("A lookup table instead of scale and offset, e.g. 0:0, 5:100 (linear between the points)")
            }
            TextField { id: nameField; placeholderText: qsTr("name"); Layout.preferredWidth: 90 }
            Button {
                text: qsTr("Add")
                highlighted: true
                onClicked: {
                    const error = root.simulation.add_binding(sourceBox.editText, targetBox.editText, scaleField.text,
                                                              offsetField.text, tableField.text, nameField.text)
                    errorLabel.text = error
                    if (!error) {
                        scaleField.text = offsetField.text = tableField.text = nameField.text = ""
                    }
                }
            }
        }

        Label {
            id: errorLabel
            visible: text.length > 0
            color: Theme.danger
            wrapMode: Text.Wrap
            Layout.fillWidth: true
            Layout.maximumWidth: Infinity
        }

        ListView {
            id: bindingList
            clip: true
            Layout.fillWidth: true
            Layout.fillHeight: true
            ScrollBar.vertical: ScrollBar {}
            model: root.simulation.bindings
            delegate: Rectangle {
                id: bindingItem
                required property var modelData
                required property int index
                width: bindingList.width - 12
                height: 36
                color: index % 2 ? "transparent" : Theme.alpha(Theme.card, 0.5)
                RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: 6
                    anchors.rightMargin: 6
                    CheckBox {
                        checked: bindingItem.modelData.enabled
                        padding: 0
                        onToggled: root.simulation.set_binding_enabled(bindingItem.index, checked)
                    }
                    Label {
                        text: `${bindingItem.modelData.source} → ${bindingItem.modelData.target}`
                        font.family: "monospace"
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                        elide: Text.ElideMiddle
                        ToolTip.visible: rowArea.containsMouse
                        ToolTip.text: bindingItem.modelData.name || text
                        MouseArea { id: rowArea; anchors.fill: parent; hoverEnabled: true }
                    }
                    Label {
                        text: bindingItem.modelData.conversion
                        color: Theme.muted
                        Layout.preferredWidth: 120
                        Layout.minimumWidth: 120
                        Layout.maximumWidth: 120
                        elide: Text.ElideRight
                    }
                    Label {
                        text: qsTr("%1 writes").arg(bindingItem.modelData.writes)
                              + (bindingItem.modelData.writes ? " · " + bindingItem.modelData.last_value : "")
                        color: Theme.muted
                        Layout.preferredWidth: 150
                        Layout.minimumWidth: 150
                        Layout.maximumWidth: 150
                        elide: Text.ElideRight
                    }
                    Label {
                        text: bindingItem.modelData.errors > 0 ? qsTr("Errors: %1").arg(bindingItem.modelData.errors) : ""
                        color: Theme.danger
                        Layout.preferredWidth: 80
                        Layout.minimumWidth: 80
                        elide: Text.ElideRight
                        ToolTip.visible: errorArea.containsMouse
                        ToolTip.text: bindingItem.modelData.error
                        MouseArea { id: errorArea; anchors.fill: parent; hoverEnabled: true }
                    }
                    ToolButton {
                        text: "✕"
                        onClicked: root.simulation.remove_binding(bindingItem.index)
                    }
                }
            }
        }

        Label {
            visible: root.simulation.binding_problems.length > 0
            text: qsTr("Problems")
            font.bold: true
            color: Theme.warning
        }
        ListView {
            visible: count > 0
            clip: true
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(contentHeight, 140)
            model: root.simulation.binding_problems
            delegate: Label {
                required property string modelData
                text: "• " + modelData
                color: Theme.warning
                wrapMode: Text.Wrap
                width: ListView.view.width
            }
        }
    }
}
