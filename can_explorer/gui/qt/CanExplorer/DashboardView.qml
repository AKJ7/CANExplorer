import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0

// Key figures and charts of a connection, session totals, database coverage and tiles pinned by the user.
ScrollView {
    id: root
    required property var connection
    readonly property var dashboard: connection.dashboard
    contentWidth: availableWidth
    clip: true

    // Click-through: e.g. a top identifier opens the overview filtered to it
    signal showPage(string page)

    // "↑ +12.5%" comparing the newest value with the one ten seconds earlier
    function trend(history) {
        if (!history || history.length < 11)
            return ""
        const previous = history[history.length - 11], latest = history[history.length - 1]
        if (previous <= 0)
            return ""
        const change = (latest - previous) / previous * 100
        return `${change >= 0 ? "↑ +" : "↓ "}${change.toFixed(1)}%`
    }

    function rate(value) {
        return value >= 100 ? value.toFixed(0) : value.toFixed(1)
    }

    function count(value) {
        return Number(value).toLocaleString(Qt.locale(), "f", 0)
    }

    function focusIdentifier(identifier) {
        const error = root.connection.focus_identifier(identifier)
        if (!error)
            root.showPage("overview")
    }

    readonly property var activity: connection.rx_history.map((rx, i) => rx + (connection.tx_history[i] || 0))
    readonly property int cardColumns: Math.max(1, Math.min(6, Math.floor(availableWidth / 230)))

    ColumnLayout {
        width: root.availableWidth
        spacing: Theme.spacing

        GridLayout {
            columns: root.cardColumns
            columnSpacing: Theme.spacing
            rowSpacing: Theme.spacing
            Layout.fillWidth: true

            StatCard {
                icon: "↓"
                value: root.rate(root.connection.rx_rate)
                label: qsTr("Received frames/s")
                trend: root.trend(root.connection.rx_history)
                trendPositive: !trend.startsWith("↓")
                accentColor: Theme.chart[0]
                history: root.connection.rx_history
            }
            StatCard {
                icon: "↑"
                value: root.rate(root.connection.tx_rate)
                label: qsTr("Transmitted frames/s")
                trend: root.trend(root.connection.tx_history)
                trendPositive: !trend.startsWith("↓")
                accentColor: Theme.chart[1]
                history: root.connection.tx_history
            }
            StatCard {
                icon: "%"
                value: root.connection.bus_load >= 0 ? root.connection.bus_load.toFixed(1) + "%" : "–"
                label: qsTr("Bus load")
                trend: root.connection.bus_load >= 0 ? root.trend(root.connection.load_history) : qsTr("bitrate unknown")
                trendPositive: !trend.startsWith("↑")
                accentColor: Theme.chart[2]
                history: root.connection.load_history
            }
            StatCard {
                icon: "!"
                value: root.count(root.connection.error_frames)
                label: qsTr("Error frames")
                trend: root.connection.bus_state ? qsTr("bus %1").arg(root.connection.bus_state) : ""
                trendPositive: root.connection.bus_state === "" || root.connection.bus_state === "active"
                accentColor: Theme.danger
            }
            // Frames lost before they were read (the kernel's receive buffer on SocketCAN), where reported
            StatCard {
                icon: "⇣"
                value: root.count(root.connection.dropped_frames)
                label: qsTr("Dropped frames")
                trend: root.connection.dropped_frames > 0 ? qsTr("frames were lost: lower the load or the filters")
                                                          : qsTr("none lost")
                trendPositive: root.connection.dropped_frames === 0
                accentColor: root.connection.dropped_frames > 0 ? Theme.warning : Theme.chart[5]
            }
            StatCard {
                readonly property var storage: root.connection.trace_storage
                icon: "▤"
                value: storage.memory_mb >= 0 ? qsTr("%1 MB").arg(storage.memory_mb.toFixed(0)) : "–"
                label: qsTr("Trace memory")
                trend: storage.memory_mb >= 0
                    ? qsTr("%1 rows · %2 compressed · %3 on disk")
                        .arg(root.count(storage.rows)).arg(root.count(storage.compressed)).arg(root.count(storage.disk))
                    : ""
                accentColor: Theme.chart[3]
            }
        }

        RowLayout {
            spacing: Theme.spacing
            Layout.fillWidth: true

            // Session totals
            Card {
                id: sessionCard
                readonly property var totals: root.dashboard.totals
                title: qsTr("Session")
                Layout.fillWidth: true
                Layout.preferredHeight: 150
                GridLayout {
                    anchors.fill: parent
                    columns: 2
                    rowSpacing: 4
                    columnSpacing: 16
                    Label { text: qsTr("Duration"); color: Theme.muted }
                    Label { text: sessionCard.totals.duration; font.bold: true; Layout.fillWidth: true; Layout.maximumWidth: Infinity }
                    Label { text: qsTr("Frames"); color: Theme.muted }
                    Label { text: root.count(sessionCard.totals.frames); font.bold: true }
                    Label { text: qsTr("Payload"); color: Theme.muted }
                    Label { text: sessionCard.totals.bytes_text; font.bold: true }
                    Label { text: qsTr("Peak frame rate"); color: Theme.muted }
                    Label { text: qsTr("%1 frames/s").arg(root.rate(sessionCard.totals.peak_rate)); font.bold: true }
                }
            }

            // How much of the traffic the database describes
            Card {
                id: coverageCard
                readonly property var coverage: root.dashboard.coverage
                title: qsTr("Database coverage")
                Layout.fillWidth: true
                Layout.preferredHeight: 150
                ColumnLayout {
                    anchors.fill: parent
                    spacing: 4
                    Label {
                        visible: !coverageCard.coverage.loaded
                        text: qsTr("Load a database to see which identifiers it knows")
                        color: Theme.muted
                        wrapMode: Text.Wrap
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                    }
                    RowLayout {
                        visible: coverageCard.coverage.loaded
                        spacing: 16
                        Label {
                            text: coverageCard.coverage.id_share >= 0 ? coverageCard.coverage.id_share.toFixed(0) + "%" : "–"
                            font.pixelSize: Theme.valueSize
                            font.bold: true
                        }
                        Label {
                            text: qsTr("of %1 identifiers known (%2)\n%3% of the frames")
                                .arg(coverageCard.coverage.total_ids).arg(coverageCard.coverage.known_ids)
                                .arg(coverageCard.coverage.traffic_share >= 0 ? coverageCard.coverage.traffic_share.toFixed(1) : "–")
                            color: Theme.muted
                        }
                    }
                    Label {
                        visible: coverageCard.coverage.loaded && coverageCard.coverage.unknown_count > 0
                        text: qsTr("Unknown (%1), most frames first:").arg(coverageCard.coverage.unknown_count)
                        color: Theme.muted
                        font.pixelSize: 12
                    }
                    Flow {
                        visible: coverageCard.coverage.loaded
                        spacing: 4
                        clip: true
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        Repeater {
                            model: coverageCard.coverage.unknown
                            Pill {
                                required property var modelData
                                text: modelData.id
                                tint: Theme.warning
                                ToolTip.visible: unknownHover.hovered
                                ToolTip.text: qsTr("%1 frames — click to show it in the overview").arg(root.count(modelData.count))
                                HoverHandler { id: unknownHover; cursorShape: Qt.PointingHandCursor }
                                TapHandler { onTapped: root.focusIdentifier(parent.modelData.id) }
                            }
                        }
                    }
                }
            }

            // CAN FD: bit rate switch share and the data phases' load
            Card {
                visible: root.connection.fd
                title: qsTr("CAN FD")
                Layout.fillWidth: true
                Layout.preferredHeight: 150
                GridLayout {
                    anchors.fill: parent
                    columns: 2
                    rowSpacing: 4
                    columnSpacing: 16
                    Label { text: qsTr("Frames with BRS"); color: Theme.muted }
                    Label {
                        text: root.dashboard.brs_share >= 0 ? root.dashboard.brs_share.toFixed(1) + "%" : "–"
                        font.bold: true
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                    }
                    Label { text: qsTr("Data-phase load"); color: Theme.muted }
                    Label {
                        text: root.dashboard.data_load >= 0 ? root.dashboard.data_load.toFixed(1) + "%" : qsTr("data bitrate unknown")
                        font.bold: true
                    }
                }
            }
        }

        // Tiles pinned by the user
        Card {
            title: qsTr("Pinned")
            Layout.fillWidth: true
            Layout.preferredHeight: 70 + (tileFlow.count > 0 ? tileFlow.implicitHeight : 30)
            headerItems: [
                Button {
                    text: qsTr("Pin…")
                    flat: true
                    onClicked: pinDialog.open()
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Pin a signal or an identifier as a gauge, a number or a sparkline")
                }
            ]
            Label {
                visible: tileFlow.count === 0
                text: qsTr("Pin signals or identifiers here (Pin…, the pin of a top identifier, or a chart's menu in Signals)")
                color: Theme.muted
                wrapMode: Text.Wrap
                width: parent.width
            }
            Flow {
                id: tileFlow
                readonly property int count: tileRepeater.count
                width: parent.width
                spacing: Theme.spacing
                Repeater {
                    id: tileRepeater
                    model: root.dashboard.tiles
                    Rectangle {
                        id: tile
                        required property var modelData
                        required property int index
                        width: 220
                        height: 150
                        radius: Theme.smallRadius
                        color: Theme.cardAlt
                        ColumnLayout {
                            anchors.fill: parent
                            anchors.margins: 8
                            spacing: 2
                            RowLayout {
                                Layout.fillWidth: true
                                Label {
                                    text: tile.modelData.title
                                    color: Theme.muted
                                    elide: Text.ElideMiddle
                                    font.pixelSize: 12
                                    Layout.fillWidth: true
                                    Layout.maximumWidth: Infinity
                                }
                                ToolButton {
                                    text: "⋯"
                                    implicitHeight: 22
                                    onClicked: tileMenu.popup()
                                    Menu {
                                        id: tileMenu
                                        MenuItem { text: qsTr("Gauge"); onTriggered: root.dashboard.set_style(tile.modelData.ident, "gauge") }
                                        MenuItem { text: qsTr("Number"); onTriggered: root.dashboard.set_style(tile.modelData.ident, "number") }
                                        MenuItem { text: qsTr("Sparkline"); onTriggered: root.dashboard.set_style(tile.modelData.ident, "sparkline") }
                                        MenuSeparator {}
                                        MenuItem { text: qsTr("Unpin"); onTriggered: root.dashboard.unpin(tile.modelData.ident) }
                                    }
                                }
                            }
                            Gauge {
                                visible: tile.modelData.style === "gauge"
                                value: tile.modelData.value
                                minimum: tile.modelData.minimum
                                maximum: tile.modelData.maximum
                                text: tile.modelData.text
                                unit: tile.modelData.unit
                                color: Theme.chart[tile.index % Theme.chart.length]
                                Layout.fillWidth: true
                                Layout.fillHeight: true
                            }
                            Label {
                                visible: tile.modelData.style !== "gauge"
                                text: tile.modelData.text + (tile.modelData.unit ? " " + tile.modelData.unit : "")
                                color: Theme.text
                                font.pixelSize: Theme.valueSize
                                font.bold: true
                                elide: Text.ElideRight
                                Layout.fillWidth: true
                                Layout.maximumWidth: Infinity
                            }
                            Sparkline {
                                visible: tile.modelData.style === "sparkline"
                                values: tile.modelData.history
                                color: Theme.chart[tile.index % Theme.chart.length]
                                Layout.fillWidth: true
                                Layout.fillHeight: true
                            }
                            Item {
                                visible: tile.modelData.style === "number"
                                Layout.fillHeight: true
                            }
                        }
                    }
                }
            }
        }

        RowLayout {
            spacing: Theme.spacing
            Layout.fillWidth: true
            Layout.preferredHeight: 340

            Card {
                title: qsTr("Bus activity (frames/s)")
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.preferredWidth: 3
                AreaChart {
                    anchors.fill: parent
                    values: root.activity
                    color: Theme.chart[0]
                }
            }
            Card {
                title: qsTr("Traffic breakdown")
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.preferredWidth: 2
                DonutChart {
                    anchors.fill: parent
                    segments: root.connection.traffic_breakdown
                    centerText: root.count(root.connection.frame_count)
                    centerLabel: qsTr("frames")
                }
            }
        }

        Card {
            title: qsTr("Top identifiers")
            Layout.fillWidth: true
            Layout.preferredHeight: 92 + Math.max(1, topList.count) * 46

            ColumnLayout {
                anchors.fill: parent
                spacing: 6

                Label {
                    visible: topList.count === 0
                    text: root.connection.connected ? qsTr("No frames yet") : qsTr("Connect to see the traffic")
                    color: Theme.muted
                }

                ListView {
                    id: topList
                    interactive: false
                    spacing: 6
                    model: root.connection.top_identifiers
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    delegate: Rectangle {
                        required property var modelData
                        required property int index
                        width: ListView.view.width
                        height: 40
                        radius: Theme.smallRadius
                        color: topHover.hovered ? Qt.lighter(Theme.cardAlt, Theme.dark ? 1.2 : 0.97) : Theme.cardAlt
                        ToolTip.visible: topHover.hovered
                        ToolTip.delay: 600
                        ToolTip.text: qsTr("Click to show %1 in the overview").arg(modelData.id)
                        HoverHandler { id: topHover; cursorShape: Qt.PointingHandCursor }
                        TapHandler { onTapped: root.focusIdentifier(parent.modelData.id) }

                        RowLayout {
                            anchors.fill: parent
                            anchors.leftMargin: 12
                            anchors.rightMargin: 8
                            spacing: 14
                            Label {
                                text: `#${index + 1}`
                                color: Theme.accent
                                font.bold: true
                                Layout.preferredWidth: 32
                            }
                            Label {
                                text: modelData.id
                                color: Theme.text
                                font.family: "monospace"
                                Layout.preferredWidth: 80
                            }
                            Label {
                                text: modelData.name || "–"
                                color: modelData.name ? Theme.text : Theme.muted
                                elide: Text.ElideRight
                                Layout.preferredWidth: 180
                            }
                            Pill {
                                text: modelData.direction
                                tint: modelData.direction === "Rx" ? Theme.chart[0] : Theme.chart[1]
                            }
                            Rectangle {
                                Layout.fillWidth: true
                                height: 8
                                radius: 4
                                color: Theme.alpha(Theme.border, 0.5)
                                Rectangle {
                                    width: parent.width * modelData.share
                                    height: parent.height
                                    radius: 4
                                    gradient: Gradient {
                                        orientation: Gradient.Horizontal
                                        GradientStop { position: 0.0; color: Theme.chart[0] }
                                        GradientStop { position: 1.0; color: Theme.chart[1] }
                                    }
                                }
                            }
                            Label {
                                text: qsTr("%1% bus").arg((modelData.bus_share * 100).toFixed(1))
                                color: Theme.muted
                                horizontalAlignment: Text.AlignRight
                                Layout.preferredWidth: 80
                                ToolTip.visible: shareHover.hovered
                                ToolTip.text: qsTr("Share of the bus time all frames took")
                                HoverHandler { id: shareHover }
                            }
                            Label {
                                text: modelData.cycle
                                color: Theme.muted
                                horizontalAlignment: Text.AlignRight
                                Layout.preferredWidth: 80
                            }
                            Label {
                                text: root.count(modelData.count)
                                color: Theme.text
                                horizontalAlignment: Text.AlignRight
                                Layout.preferredWidth: 80
                            }
                            ToolButton {
                                text: "📌"
                                implicitHeight: 30
                                ToolTip.visible: hovered
                                ToolTip.text: qsTr("Pin its frame rate to the dashboard")
                                onClicked: root.dashboard.pin_identifier(modelData.id, "sparkline")
                            }
                        }
                    }
                }
            }
        }
    }

    // Pins a signal or an identifier
    Dialog {
        id: pinDialog
        title: qsTr("Pin to the dashboard")
        modal: true
        anchors.centerIn: Overlay.overlay
        standardButtons: Dialog.Ok | Dialog.Cancel
        property string error: ""
        readonly property var signalKeys: {
            const keys = root.connection.database_signals.map(info => info.key)
            for (const key of root.connection.tracked_signals)
                if (keys.indexOf(key) < 0)
                    keys.push(key)
            return keys
        }
        onAboutToShow: error = ""
        onAccepted: {
            const style = ["gauge", "number", "sparkline"][styleBox.currentIndex]
            error = kindBox.currentIndex === 0 ? root.dashboard.pin_signal(signalBox.editText, style)
                                               : root.dashboard.pin_identifier(identifierField.text, style)
            if (error)
                Qt.callLater(pinDialog.open)
        }
        GridLayout {
            columns: 2
            columnSpacing: 12
            rowSpacing: 8
            implicitWidth: 460
            Label { text: qsTr("Pin") }
            ComboBox {
                id: kindBox
                model: [qsTr("Signal"), qsTr("Identifier (frame rate)")]
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
            Label { text: kindBox.currentIndex === 0 ? qsTr("Signal") : qsTr("Identifier") }
            StackLayout {
                currentIndex: kindBox.currentIndex
                Layout.fillWidth: true
                Layout.preferredHeight: signalBox.implicitHeight
                ComboBox {
                    id: signalBox
                    editable: true
                    model: pinDialog.signalKeys
                }
                TextField {
                    id: identifierField
                    placeholderText: qsTr("e.g. 7E8 or 18FEF1FE")
                }
            }
            Label { text: qsTr("As") }
            ComboBox {
                id: styleBox
                model: [qsTr("Gauge"), qsTr("Number"), qsTr("Sparkline")]
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
            Label {
                visible: pinDialog.error.length > 0
                text: pinDialog.error
                color: Theme.danger
                wrapMode: Text.Wrap
                Layout.columnSpan: 2
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
        }
    }
}
