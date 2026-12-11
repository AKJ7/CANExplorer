import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0


// ISOBUS: the VT object pools and Task Controller DDOPs transferred on the bus or opened from a file, as a tree of
// objects, with a rough drawing of a mask.
ColumnLayout {
    id: root
    required property var connection
    readonly property var isobus: connection.isobus

    function report(message) {
        statusLabel.text = message
    }

    spacing: 4

    RowLayout {
        Layout.fillWidth: true
        Layout.margins: 4

        Label { text: qsTr("Object pools"); font.bold: true }
        Button {
            text: qsTr("Scan trace")
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Collect the VT object pools and Task Controller DDOPs transferred in the trace")
            onClicked: root.report(root.isobus.scan())
        }
        Button {
            text: qsTr("Open file…")
            onClicked: openDialog.open()
        }
        Button {
            text: qsTr("Save pool…")
            enabled: root.isobus.selected >= 0
            onClicked: saveDialog.open()
        }
        Button {
            readonly property string state: root.isobus.upload_state
            visible: root.connection.can_transmit
            text: state === "uploading" ? qsTr("Uploading…") : state === "connected" ? qsTr("Stop working set") : qsTr("Upload to VT")
            enabled: root.connection.connected && (state !== "" || (root.isobus.selected >= 0 && root.isobus.pools[root.isobus.selected].kind === "vt"))
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Experimental: claim an address as a working set and upload the selected object pool to the VT on the bus")
            onClicked: state === "" || (state !== "uploading" && state !== "connected")
                       ? root.report(root.isobus.upload_to_vt())
                       : root.isobus.stop_working_set()
        }
        Label {
            text: root.isobus.upload_state === "connected" ? qsTr("Working set shown on the VT")
                : root.isobus.upload_state === "uploading" || root.isobus.upload_state === "" ? "" : root.isobus.upload_state
            color: root.isobus.upload_state === "connected" ? Theme.success : Theme.danger
            visible: text !== ""
        }
        Label {
            id: statusLabel
            color: Theme.muted
            elide: Text.ElideRight
            Layout.fillWidth: true
        }
    }

    SplitView {
        Layout.fillWidth: true
        Layout.fillHeight: true

        ListView {
            id: poolList
            SplitView.preferredWidth: 240
            clip: true
            model: root.isobus.pools
            delegate: ItemDelegate {
                width: ListView.view.width
                text: modelData.label
                highlighted: modelData.index === root.isobus.selected
                onClicked: root.isobus.select(modelData.index)
            }
            Label {
                anchors.centerIn: parent
                width: parent.width - 16
                wrapMode: Text.WordWrap
                horizontalAlignment: Text.AlignHCenter
                visible: poolList.count === 0
                color: Theme.muted
                text: qsTr("Scan the trace for transferred pools, or open an .iop or DDOP file")
            }
        }

        ColumnLayout {
            SplitView.fillWidth: true
            spacing: 2

            Label {
                text: root.isobus.note
                color: Theme.muted
                Layout.leftMargin: 4
            }
            ListView {
                id: objectList
                Layout.fillWidth: true
                Layout.fillHeight: true
                clip: true
                model: root.isobus.rows
                ScrollBar.vertical: ScrollBar {}
                delegate: ItemDelegate {
                    width: ListView.view.width
                    height: 24
                    leftPadding: 6 + 16 * modelData.depth
                    contentItem: Label {
                        text: "<b>" + modelData.id + "</b> " + modelData.type + "  <font color='" + Theme.muted + "'>" + modelData.detail + "</font>"
                        textFormat: Text.StyledText
                        elide: Text.ElideRight
                    }
                    ToolTip.visible: hovered && modelData.detail.length > 60
                    ToolTip.text: modelData.detail
                    onClicked: if (modelData.mask) root.report(root.isobus.draw(modelData.id))
                }
            }
        }

        ColumnLayout {
            SplitView.preferredWidth: 360
            spacing: 2

            RowLayout {
                Label { text: qsTr("Draw") }
                ComboBox {
                    id: maskBox
                    Layout.fillWidth: true
                    model: root.isobus.masks
                    textRole: "label"
                    valueRole: "id"
                    onActivated: root.report(root.isobus.draw(currentValue))
                }
            }
            Image {
                Layout.fillWidth: true
                Layout.fillHeight: true
                fillMode: Image.PreserveAspectFit
                source: root.isobus.drawing
                cache: false
            }
            Label {
                Layout.fillWidth: true
                wrapMode: Text.WordWrap
                color: Theme.muted
                text: qsTr("A rough drawing for debugging, not a VT: fonts, pictures and clipping are not reproduced.")
            }
        }
    }

    FileChooser {
        id: openDialog
        title: qsTr("Open an object pool or DDOP")
        fileMode: FileChooser.OpenFile
        nameFilters: [qsTr("ISOBUS object pools (*.iop *.ddop *.bin)"), qsTr("All files (*)")]
        onAccepted: root.report(root.isobus.open_file(selectedFile))
    }
    FileChooser {
        id: saveDialog
        title: qsTr("Save the pool")
        fileMode: FileChooser.SaveFile
        nameFilters: [qsTr("VT object pool (*.iop)"), qsTr("DDOP (*.ddop)"), qsTr("All files (*)")]
        onAccepted: root.report(root.isobus.save(selectedFile) || qsTr("Saved"))
    }
}
