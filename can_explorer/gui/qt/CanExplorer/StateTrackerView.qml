import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0
import CanExplorer.Plots 1.0


// A timing diagram: digital signals, variables and conditions as levels or labelled bands, messages, error frames,
// NM and diagnostics as events. Time axis and cursors C1/C2 are those of the Signals view.
ColumnLayout {
    id: root
    required property var connection
    readonly property var tracker: connection.state_tracker
    readonly property var view: connection.plot_view
    property string status: ""
    spacing: 8

    readonly property var targets: kindBox.currentValue === "signal" ? root.tracker.signal_targets
        : kindBox.currentValue === "message" ? root.tracker.message_targets
        : kindBox.currentValue === "variable" ? root.tracker.variable_targets : []
    readonly property string placeholder: ({
        signal: qsTr("Message.Signal"),
        variable: qsTr("variable name"),
        condition: qsTr("e.g. EngineData.GearPosition == Second, or 7E8 data[1] == 0x7F"),
        nm: qsTr("NM identifiers (default 500-5FF)"),
        message: qsTr("message name or hex identifier"),
        error_frames: "",
        bus_off: "",
        diagnostics: qsTr("request,response (default 7E0,7E8)")
    })[kindBox.currentValue] || ""
    readonly property bool needsTarget: ["error_frames", "bus_off"].indexOf(kindBox.currentValue) < 0

    function addRow() {
        const error = root.tracker.add_row(kindBox.currentValue, targetBox.editText, labelField.text)
        root.status = error
        if (!error) {
            targetBox.editText = ""
            labelField.text = ""
        }
    }

    // Adding rows
    RowLayout {
        Layout.fillWidth: true
        spacing: 8
        ComboBox {
            id: kindBox
            model: root.tracker.kinds
            textRole: "title"
            valueRole: "key"
            Layout.preferredWidth: 150
        }
        ComboBox {
            id: targetBox
            editable: true
            visible: root.needsTarget
            model: root.targets
            Layout.fillWidth: true
            Layout.minimumWidth: 220
            onAccepted: root.addRow()
            Label {
                anchors.fill: parent
                anchors.leftMargin: 10
                verticalAlignment: Text.AlignVCenter
                visible: targetBox.editText === ""
                text: root.placeholder
                color: Theme.muted
                elide: Text.ElideRight
            }
        }
        Item { visible: !root.needsTarget; Layout.fillWidth: true }
        TextField {
            id: labelField
            placeholderText: qsTr("label (optional)")
            Layout.preferredWidth: 140
            onAccepted: root.addRow()
        }
        Button {
            text: qsTr("Add row")
            onClicked: root.addRow()
        }
        ToolSeparator {}
        Button {
            text: qsTr("Live")
            checkable: true
            checked: root.view.follow
            onClicked: root.view.follow_live()
        }
        Button {
            text: qsTr("Fit all")
            onClicked: root.view.fit_all()
        }
        Button {
            text: qsTr("Clear cursors")
            enabled: root.view.has_cursors
            onClicked: root.view.clear_cursors()
        }
    }

    Label {
        text: root.status
        visible: text.length > 0
        color: Theme.danger
        wrapMode: Text.Wrap
        Layout.fillWidth: true
    }

    Label {
        visible: root.tracker.count === 0
        text: qsTr("Add rows to see states and events over time: value-table signals as bands, bit signals as levels, messages, error frames, bus off, NM and diagnostics as events, and conditions as true/false. The time axis and the cursors are those of the Signals view.")
        color: Theme.muted
        wrapMode: Text.Wrap
        verticalAlignment: Text.AlignTop
        Layout.fillWidth: true
        Layout.fillHeight: true  // Takes the room of the diagram, so the toolbar stays at the top
    }

    // The diagram
    Flickable {
        id: flick
        clip: true
        visible: root.tracker.count > 0
        contentHeight: Math.max(height, root.tracker.count * plot.row_height + 24)
        boundsBehavior: Flickable.StopAtBounds
        interactive: false
        Layout.fillWidth: true
        Layout.fillHeight: true
        ScrollBar.vertical: ScrollBar {}

        StateTrackerPlot {
            id: plot
            width: flick.width
            height: flick.contentHeight
            view: root.view
            controller: root.tracker
            palette: Theme.chart
            text_color: Theme.text
            grid_color: Theme.border
            cursor_color: Theme.warning
            alarm_color: Theme.danger

            // Wheel: zoom around the mouse (Shift+wheel scrolls the rows); drag: pan; click: C1, Shift+click or
            // right click: C2; double click: back to live; right click on a row's name: its menu
            WheelHandler {
                acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                onWheel: event => {
                    if (event.modifiers & Qt.ShiftModifier)
                        flick.contentY = Math.max(0, Math.min(flick.contentHeight - flick.height,
                                                              flick.contentY - event.angleDelta.y))
                    else
                        root.view.zoom(event.angleDelta.y > 0 ? 0.8 : 1.25, plot.time_at(point.position.x))
                }
            }
            DragHandler {
                id: panHandler
                target: null
                property real lastX: 0
                onActiveChanged: lastX = centroid.position.x
                onCentroidChanged: {
                    if (!active)
                        return
                    const dx = centroid.position.x - lastX
                    lastX = centroid.position.x
                    root.view.pan(-dx * plot.seconds_per_pixel())
                }
            }
            TapHandler {
                acceptedButtons: Qt.LeftButton | Qt.RightButton
                onTapped: (eventPoint, button) => {
                    const row = plot.row_at(eventPoint.position.y)
                    if (eventPoint.position.x < 170) {
                        if (row >= 0) {
                            rowMenu.row = row
                            rowMenu.popup()
                        }
                        return
                    }
                    root.view.set_cursor(button === Qt.RightButton || (point.modifiers & Qt.ShiftModifier) ? 1 : 0,
                                         plot.time_at(eventPoint.position.x))
                }
                onDoubleTapped: root.view.follow_live()
            }
            HoverHandler {
                cursorShape: panHandler.active ? Qt.ClosedHandCursor : Qt.CrossCursor
            }
        }
    }

    Menu {
        id: rowMenu
        property int row: -1
        MenuItem { text: qsTr("C1 to the next edge"); onTriggered: root.status = root.tracker.jump(rowMenu.row, 0, true) }
        MenuItem { text: qsTr("C1 to the previous edge"); onTriggered: root.status = root.tracker.jump(rowMenu.row, 0, false) }
        MenuItem { text: qsTr("C2 to the next edge"); onTriggered: root.status = root.tracker.jump(rowMenu.row, 1, true) }
        MenuItem { text: qsTr("C2 to the previous edge"); onTriggered: root.status = root.tracker.jump(rowMenu.row, 1, false) }
        MenuSeparator {}
        MenuItem { text: qsTr("Move up"); enabled: rowMenu.row > 0; onTriggered: root.tracker.move_row(rowMenu.row, rowMenu.row - 1) }
        MenuItem {
            text: qsTr("Move down")
            enabled: rowMenu.row >= 0 && rowMenu.row < root.tracker.count - 1
            onTriggered: root.tracker.move_row(rowMenu.row, rowMenu.row + 1)
        }
        MenuItem { text: qsTr("Remove"); onTriggered: root.tracker.remove_row(rowMenu.row) }
    }

    // Values at the cursors and the edges between them
    Card {
        visible: root.tracker.count > 0
        padding: 10
        Layout.fillWidth: true
        Layout.preferredHeight: Math.min(260, 64 + root.tracker.rows.length * 28)

        ColumnLayout {
            anchors.fill: parent
            spacing: 4
            Label {
                text: root.view.has_cursors
                    ? [root.view.cursor_times.c1 ? `C1 ${root.view.cursor_times.c1} s` : "",
                       root.view.cursor_times.c2 ? `C2 ${root.view.cursor_times.c2} s` : "",
                       root.view.cursor_times.delta ? `Δt ${root.view.cursor_times.delta}` : ""].filter(t => t).join("     ")
                    : qsTr("Click to set cursor C1, Shift+click or right click for C2; the edge columns count between the cursors (else in the visible range). Click a row's name to jump to its edges.")
                color: root.view.has_cursors ? Theme.warning : Theme.muted
                wrapMode: Text.Wrap
                Layout.fillWidth: true
            }
            ListView {
                id: readout
                clip: true
                model: root.tracker.rows
                Layout.fillWidth: true
                Layout.fillHeight: true
                ScrollBar.vertical: ScrollBar {}
                header: RowLayout {
                    width: readout.width
                    Label { text: qsTr("Row"); color: Theme.muted; Layout.preferredWidth: 220 }
                    Label { text: "C1"; color: Theme.muted; Layout.preferredWidth: 110 }
                    Label { text: "C2"; color: Theme.muted; Layout.preferredWidth: 110 }
                    Label { text: qsTr("Edges"); color: Theme.muted; Layout.preferredWidth: 60 }
                    Label { text: qsTr("First … last edge"); color: Theme.muted; Layout.fillWidth: true }
                    Label { text: qsTr("Jump C1 / C2"); color: Theme.muted; Layout.preferredWidth: 180 }
                }
                delegate: RowLayout {
                    required property var modelData
                    width: readout.width
                    height: 28
                    Label {
                        text: modelData.title
                        elide: Text.ElideMiddle
                        Layout.preferredWidth: 220
                        ToolTip.visible: titleHover.hovered && modelData.problem !== ""
                        ToolTip.text: modelData.problem
                        HoverHandler { id: titleHover }
                        color: modelData.problem ? Theme.danger : Theme.text
                    }
                    Label { text: modelData.c1 || "–"; Layout.preferredWidth: 110; elide: Text.ElideRight }
                    Label { text: modelData.c2 || "–"; Layout.preferredWidth: 110; elide: Text.ElideRight }
                    Label { text: String(modelData.edges); Layout.preferredWidth: 60 }
                    Label { text: modelData.span || "–"; Layout.fillWidth: true; elide: Text.ElideRight }
                    RowLayout {
                        Layout.preferredWidth: 180
                        spacing: 2
                        ToolButton { text: "◀1"; onClicked: root.status = root.tracker.jump(modelData.index, 0, false) }
                        ToolButton { text: "1▶"; onClicked: root.status = root.tracker.jump(modelData.index, 0, true) }
                        ToolButton { text: "◀2"; onClicked: root.status = root.tracker.jump(modelData.index, 1, false) }
                        ToolButton { text: "2▶"; onClicked: root.status = root.tracker.jump(modelData.index, 1, true) }
                        ToolButton { text: "✕"; onClicked: root.tracker.remove_row(modelData.index) }
                    }
                }
            }
        }
    }
}
