import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0

// Bus health: error state, error frames, error counters and the load over up to an hour; the error types, the
// identifiers on the bus before the errors, node presence, alerts and the CAN FD bit rate switch share.
ScrollView {
    id: root
    required property var connection
    readonly property var health: connection.bus_health
    contentWidth: availableWidth
    clip: true

    // Click-through: an identifier opens the overview filtered to it, an error event the trace at its time
    signal showPage(string page)
    signal openTraceAt(real timestamp)

    function thresholdLines() {
        return root.health.thresholds.map(threshold => ({
            value: threshold.value,
            label: threshold.label,
            color: root.stateColor(threshold.state)
        }))
    }

    function formatSeconds(seconds) {
        return seconds >= 3600 ? qsTr("%1 h").arg((seconds / 3600).toFixed(1))
             : seconds >= 60 ? qsTr("%1 min").arg((seconds / 60).toFixed(1)) : qsTr("%1 s").arg(seconds.toFixed(0))
    }

    function stateColor(state) {
        return state === "active" ? Theme.success : state === "warning" ? Theme.warning
             : state === "passive" ? Theme.chart[4] : state === "bus-off" ? Theme.danger : Theme.muted
    }

    function stateText(state) {
        return state === "active" ? qsTr("Error active") : state === "warning" ? qsTr("Error warning")
             : state === "passive" ? qsTr("Error passive") : state === "bus-off" ? qsTr("Bus off") : qsTr("Unknown")
    }

    ColumnLayout {
        width: root.availableWidth
        spacing: Theme.spacing

        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            Label { text: qsTr("Last"); color: Theme.muted }
            Repeater {
                model: root.health.windows
                Button {
                    required property var modelData
                    text: modelData.name
                    checkable: true
                    checked: root.health.window === modelData.value
                    onClicked: root.health.set_window(modelData.value)
                }
            }
            Item { Layout.fillWidth: true }
            Button {
                text: qsTr("Reset")
                ToolTip.visible: hovered
                ToolTip.text: qsTr("Forget the history and the counts")
                onClicked: root.health.clear()
            }
        }

        RowLayout {
            spacing: Theme.spacing
            Layout.fillWidth: true

            StatCard {
                icon: "♥"
                value: root.stateText(root.health.state)
                label: qsTr("Error state")
                trend: root.health.state === "" ? qsTr("not reported yet") : ""
                accentColor: root.stateColor(root.health.state)
            }
            StatCard {
                icon: "!"
                value: root.health.error_frames.toLocaleString(Qt.locale(), "f", 0)
                label: qsTr("Error frames")
                trend: root.health.peak_errors > 0 ? qsTr("peak %1/s in the last %2").arg(root.health.peak_errors).arg(root.health.window_text) : ""
                trendPositive: false
                accentColor: Theme.danger
                history: root.health.errors
            }
            StatCard {
                icon: "#"
                value: root.health.has_counters ? root.health.counters_text : "–"
                label: qsTr("Error counters")
                trend: root.health.has_counters ? "" : qsTr("not reported by the interface")
                trendPositive: false
                accentColor: Theme.chart[4]
            }
            StatCard {
                icon: "⏻"
                value: `${root.health.bus_off_count} / ${root.health.passive_count}`
                label: qsTr("Bus off / error passive")
                trend: root.health.bus_off_count > 0 ? qsTr("bus off occurred") : ""
                trendPositive: false
                accentColor: Theme.chart[0]
            }
        }

        Card {
            title: qsTr("Error state over the last %1").arg(root.health.window_text)
            Layout.fillWidth: true
            Layout.preferredHeight: 104

            ColumnLayout {
                anchors.fill: parent
                spacing: 6
                Rectangle {
                    id: timelineBar
                    Layout.fillWidth: true
                    Layout.preferredHeight: 22
                    radius: 4
                    color: Theme.cardAlt
                    clip: true
                    Repeater {
                        model: root.health.timeline
                        Rectangle {
                            required property var modelData
                            x: modelData.start * timelineBar.width
                            width: Math.max(2, (modelData.end - modelData.start) * timelineBar.width)
                            height: timelineBar.height
                            color: root.stateColor(modelData.state)
                            ToolTip.visible: segmentArea.containsMouse
                            ToolTip.text: root.stateText(modelData.state)
                            MouseArea {
                                id: segmentArea
                                anchors.fill: parent
                                hoverEnabled: true
                            }
                        }
                    }
                }
                // The states with the time spent in each over the window
                RowLayout {
                    spacing: 14
                    Repeater {
                        model: ["active", "warning", "passive", "bus-off", "unknown"]
                        RowLayout {
                            required property string modelData
                            readonly property var time: root.health.state_times.find(entry => entry.state === modelData)
                            spacing: 4
                            Rectangle { width: 10; height: 10; radius: 2; color: root.stateColor(modelData) }
                            Label {
                                text: root.stateText(modelData) + (parent.time
                                    ? ` ${root.formatSeconds(parent.time.seconds)} (${(parent.time.share * 100).toFixed(0)}%)` : "")
                                color: parent.time ? Theme.text : Theme.muted
                                font.pixelSize: 12
                            }
                        }
                    }
                }
            }
        }

        RowLayout {
            spacing: Theme.spacing
            Layout.fillWidth: true
            Layout.preferredHeight: 260

            Card {
                title: root.health.peak_load >= 0 ? qsTr("Bus load [%] (peak %1%)").arg(root.health.peak_load.toFixed(1))
                                                 : qsTr("Frames per second (bitrate unknown)")
                Layout.fillWidth: true
                Layout.fillHeight: true
                AreaChart {
                    anchors.fill: parent
                    values: root.health.peak_load >= 0 ? root.health.load : root.health.frame_rate
                    capacity: root.health.points
                    startLabel: "-" + root.health.window_text
                    color: Theme.chart[0]
                }
            }
            Card {
                title: qsTr("Error frames per %1").arg(root.health.bucket > 1 ? qsTr("%1 s (peak)").arg(root.health.bucket) : qsTr("second"))
                Layout.fillWidth: true
                Layout.fillHeight: true
                AreaChart {
                    anchors.fill: parent
                    values: root.health.errors
                    capacity: root.health.points
                    startLabel: "-" + root.health.window_text
                    color: Theme.danger
                }
            }
        }

        RowLayout {
            visible: root.health.has_counters
            spacing: Theme.spacing
            Layout.fillWidth: true
            Layout.preferredHeight: 220

            Card {
                title: qsTr("Transmit error counter (TEC)")
                Layout.fillWidth: true
                Layout.fillHeight: true
                AreaChart {
                    anchors.fill: parent
                    values: root.health.tec
                    capacity: root.health.points
                    startLabel: "-" + root.health.window_text
                    color: Theme.chart[4]
                    thresholds: root.thresholdLines()
                }
            }
            Card {
                title: qsTr("Receive error counter (REC)")
                Layout.fillWidth: true
                Layout.fillHeight: true
                AreaChart {
                    anchors.fill: parent
                    values: root.health.rec
                    capacity: root.health.points
                    startLabel: "-" + root.health.window_text
                    color: Theme.chart[5]
                    thresholds: root.thresholdLines().filter(threshold => threshold.label !== "bus off")
                }
            }
        }

        // What the errors are, and which identifier was on the bus just before them
        RowLayout {
            visible: root.health.error_frames > 0
            spacing: Theme.spacing
            Layout.fillWidth: true
            Layout.preferredHeight: 230

            Card {
                id: typesCard
                readonly property int largest: Math.max(1, ...root.health.error_types.map(entry => entry.count))
                title: qsTr("Error types")
                Layout.fillWidth: true
                Layout.fillHeight: true
                ColumnLayout {
                    anchors.fill: parent
                    spacing: 4
                    Repeater {
                        model: root.health.error_types
                        RowLayout {
                            required property var modelData
                            spacing: 8
                            Layout.fillWidth: true
                            Label { text: modelData.name; Layout.preferredWidth: 140; elide: Text.ElideRight }
                            Rectangle {
                                Layout.fillWidth: true
                                height: 8
                                radius: 4
                                color: Theme.alpha(Theme.border, 0.5)
                                Rectangle {
                                    width: parent.width * modelData.count / typesCard.largest
                                    height: parent.height
                                    radius: 4
                                    color: Theme.danger
                                }
                            }
                            Label { text: modelData.count; Layout.preferredWidth: 50; horizontalAlignment: Text.AlignRight }
                        }
                    }
                    Label {
                        readonly property var directions: root.health.error_directions
                        visible: directions.tx + directions.rx > 0
                        text: qsTr("While transmitting: %1 · while receiving: %2").arg(directions.tx).arg(directions.rx)
                        color: Theme.muted
                        font.pixelSize: 12
                    }
                    Label {
                        visible: root.health.error_locations.length > 0
                        text: qsTr("Where: %1").arg(root.health.error_locations.slice(0, 4)
                            .map(entry => `${entry.location} (${entry.count})`).join(", "))
                        color: Theme.muted
                        font.pixelSize: 12
                        elide: Text.ElideRight
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                    }
                    Item { Layout.fillHeight: true }
                }
            }

            Card {
                title: qsTr("Identifier on the bus before the errors")
                Layout.fillWidth: true
                Layout.fillHeight: true
                ColumnLayout {
                    anchors.fill: parent
                    spacing: 4
                    Label {
                        text: qsTr("The node sending these is the first suspect; click one to show it in the overview")
                        color: Theme.muted
                        font.pixelSize: 12
                        wrapMode: Text.Wrap
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                    }
                    Repeater {
                        model: root.health.preceding_ids
                        Rectangle {
                            required property var modelData
                            Layout.fillWidth: true
                            height: 28
                            radius: Theme.smallRadius
                            color: precedingHover.hovered ? Theme.cardAlt : "transparent"
                            HoverHandler { id: precedingHover; cursorShape: Qt.PointingHandCursor }
                            TapHandler {
                                onTapped: if (!root.connection.focus_identifier(parent.modelData.id)) root.showPage("overview")
                            }
                            RowLayout {
                                anchors.fill: parent
                                anchors.leftMargin: 6
                                anchors.rightMargin: 6
                                spacing: 10
                                Label { text: modelData.id; font.family: "monospace"; Layout.preferredWidth: 80 }
                                Label {
                                    text: modelData.name + (modelData.senders ? ` (${modelData.senders})` : "")
                                    color: modelData.name ? Theme.text : Theme.muted
                                    elide: Text.ElideRight
                                    Layout.fillWidth: true
                                    Layout.maximumWidth: Infinity
                                }
                                Label {
                                    text: qsTr("%1 errors (%2%)").arg(modelData.count).arg((modelData.share * 100).toFixed(0))
                                    color: Theme.muted
                                }
                            }
                        }
                    }
                    Item { Layout.fillHeight: true }
                }
            }
        }

        RowLayout {
            spacing: Theme.spacing
            Layout.fillWidth: true

            // Nodes of the database whose cyclic messages stopped
            Card {
                visible: root.health.nodes.length > 0
                title: qsTr("Node presence")
                Layout.fillWidth: true
                Layout.preferredHeight: 70 + root.health.nodes.length * 28
                ColumnLayout {
                    anchors.fill: parent
                    spacing: 4
                    Repeater {
                        model: root.health.nodes
                        RowLayout {
                            required property var modelData
                            spacing: 10
                            Layout.fillWidth: true
                            Pill {
                                text: modelData.state === "present" ? qsTr("present")
                                    : modelData.state === "partial" ? qsTr("partial") : qsTr("absent")
                                tint: modelData.state === "present" ? Theme.success
                                    : modelData.state === "partial" ? Theme.warning : Theme.danger
                            }
                            Label { text: modelData.name; font.bold: true; Layout.preferredWidth: 140; elide: Text.ElideRight }
                            Label {
                                text: modelData.missing ? qsTr("missing: %1").arg(modelData.missing)
                                                        : qsTr("%1 cyclic messages").arg(modelData.messages)
                                color: Theme.muted
                                elide: Text.ElideRight
                                Layout.fillWidth: true
                                Layout.maximumWidth: Infinity
                            }
                        }
                    }
                }
            }

            // CAN FD
            Card {
                visible: root.health.fd
                title: qsTr("CAN FD")
                Layout.fillWidth: true
                Layout.preferredHeight: 110
                GridLayout {
                    anchors.fill: parent
                    columns: 2
                    columnSpacing: 16
                    Label { text: qsTr("Frames with bit rate switch"); color: Theme.muted }
                    Label { text: root.health.brs_share >= 0 ? root.health.brs_share.toFixed(1) + "%" : "–"; font.bold: true }
                    Label { text: qsTr("Data-phase load"); color: Theme.muted }
                    Label {
                        text: root.health.data_load >= 0 ? root.health.data_load.toFixed(1) + "%" : qsTr("data bitrate unknown")
                        font.bold: true
                    }
                }
            }

            // Alert thresholds
            Card {
                title: qsTr("Alerts")
                Layout.fillWidth: true
                Layout.preferredHeight: 110 + root.health.alert_rules.length * 30
                headerItems: [
                    Button {
                        text: qsTr("Add…")
                        flat: true
                        onClicked: alertDialog.open()
                    }
                ]
                ColumnLayout {
                    anchors.fill: parent
                    spacing: 4
                    Label {
                        visible: root.health.alert_rules.length === 0
                        text: qsTr("Notify or start recording when the load or the error rate exceeds a threshold, or the error state changes")
                        color: Theme.muted
                        wrapMode: Text.Wrap
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                    }
                    Repeater {
                        model: root.health.alert_rules
                        RowLayout {
                            required property var modelData
                            required property int index
                            spacing: 6
                            Layout.fillWidth: true
                            CheckBox {
                                checked: modelData.enabled
                                onToggled: {
                                    const rules = root.health.alert_rules.map(rule => Object.assign({}, rule))
                                    rules[index].enabled = checked
                                    root.health.set_alert_rules(rules)
                                }
                            }
                            Label { text: modelData.text; elide: Text.ElideRight; Layout.fillWidth: true; Layout.maximumWidth: Infinity }
                            ToolButton {
                                text: "✕"
                                onClicked: root.health.set_alert_rules(root.health.alert_rules.filter((_, other) => other !== index))
                            }
                        }
                    }
                    Label {
                        visible: root.health.last_alert.length > 0
                        text: qsTr("Last: %1").arg(root.health.last_alert)
                        color: Theme.warning
                        elide: Text.ElideRight
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                    }
                }
            }
        }

        Card {
            title: qsTr("Error events")
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(320, 60 + eventList.count * 26)

            ListView {
                id: eventList
                anchors.fill: parent
                clip: true
                model: root.health.events
                ScrollBar.vertical: ScrollBar {}
                // A click opens the trace at the event's time
                delegate: Rectangle {
                    required property var modelData
                    width: eventList.width - 12
                    height: 26
                    radius: Theme.smallRadius
                    color: eventHover.hovered ? Theme.cardAlt : "transparent"
                    HoverHandler { id: eventHover; cursorShape: Qt.PointingHandCursor }
                    TapHandler { onTapped: root.openTraceAt(parent.modelData.timestamp) }
                    RowLayout {
                        anchors.fill: parent
                        anchors.leftMargin: 4
                        spacing: 10
                        Label { text: modelData.time; font.family: "monospace"; color: Theme.muted }
                        Rectangle {
                            width: 8
                            height: 8
                            radius: 4
                            color: root.stateColor(modelData.state)
                            visible: modelData.state.length > 0
                        }
                        Label { text: modelData.text; elide: Text.ElideRight; Layout.fillWidth: true; Layout.maximumWidth: Infinity }
                        Label {
                            visible: modelData.previous_id.length > 0
                            text: qsTr("after %1").arg(modelData.previous_id)
                            color: Theme.muted
                            font.family: "monospace"
                        }
                    }
                }
            }
            Label {
                anchors.centerIn: parent
                visible: eventList.count === 0
                text: qsTr("No error frames received")
                color: Theme.muted
            }
        }
    }

    // A new alert rule
    Dialog {
        id: alertDialog
        title: qsTr("New alert")
        modal: true
        anchors.centerIn: Overlay.overlay
        width: Math.min(380, Overlay.overlay.width - 48)
        standardButtons: Dialog.Ok | Dialog.Cancel
        readonly property var kinds: ["load", "error_rate", "state"]
        readonly property var states: ["change", "warning", "passive", "bus-off"]
        onAccepted: {
            const kind = kinds[kindBox.currentIndex]
            const rule = {
                kind: kind,
                threshold: Number(thresholdField.text || 0),
                state: states[stateBox.currentIndex],
                action: actionBox.currentIndex === 1 ? "record" : "notify",
                enabled: true,
            }
            root.health.set_alert_rules(root.health.alert_rules.concat([rule]))
        }
        GridLayout {
            columns: 2
            columnSpacing: 12
            rowSpacing: 8
            width: alertDialog.availableWidth
            Label { text: qsTr("When") }
            ComboBox {
                id: kindBox
                model: [qsTr("the bus load exceeds"), qsTr("the error frames per second exceed"), qsTr("the error state")]
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
            Label { text: kindBox.currentIndex === 0 ? qsTr("Percent") : kindBox.currentIndex === 1 ? qsTr("Errors/s") : qsTr("State") }
            StackLayout {
                currentIndex: kindBox.currentIndex === 2 ? 1 : 0
                Layout.fillWidth: true
                Layout.preferredHeight: thresholdField.implicitHeight
                TextField {
                    id: thresholdField
                    text: "80"
                    validator: DoubleValidator { bottom: 0 }
                }
                ComboBox {
                    id: stateBox
                    model: [qsTr("changes"), qsTr("is warning or worse"), qsTr("is passive or worse"), qsTr("is bus off")]
                    Layout.maximumWidth: Infinity
                }
            }
            Label { text: qsTr("Then") }
            ComboBox {
                id: actionBox
                model: [qsTr("notify"), qsTr("notify and start recording")]
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
        }
    }
}
