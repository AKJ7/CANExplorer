import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0
import CanExplorer.Plots 1.0


SplitView {
    id: root
    required property var connection
    readonly property var view: connection.plot_view
    readonly property var colors: Theme.chart
    property string status: ""

    function format(value) {
        return value === "" || value === undefined ? "–" : Number(value).toPrecision(6).replace(/\.?0+$/, "")
    }

    // Signal list
    ColumnLayout {
        SplitView.preferredWidth: 280
        SplitView.minimumWidth: 180

        Label {
            text: root.connection.database_file
                ? qsTr("Signals — check to plot")
                : qsTr("Load a signal database to plot signals, or plot bit fields from the Reverse engineering page")
            padding: 4
            wrapMode: Text.Wrap
            Layout.fillWidth: true
            Layout.maximumWidth: Infinity
        }
        TextField {
            id: signalFilter
            placeholderText: qsTr("Search signals")
            enabled: root.connection.database_file !== ""
            Layout.fillWidth: true
            onTextChanged: root.connection.set_signal_search(text)
            Component.onCompleted: root.connection.set_signal_search(text)
        }
        ListView {
            id: signalList
            clip: true
            Layout.fillWidth: true
            Layout.fillHeight: true
            ScrollBar.vertical: ScrollBar {}
            // Filtered in Python: see signal_list
            model: root.connection.signal_list
            delegate: CheckDelegate {
                required property var modelData
                width: signalList.width
                text: modelData.key + (modelData.unit ? ` [${modelData.unit}]` : "")
                checked: modelData.tracked
                onToggled: {
                    if (checked)
                        root.connection.track_signal(modelData.message, modelData.signal, modelData.unit)
                    else
                        root.connection.untrack_signal(modelData.message, modelData.signal)
                    // A click replaces the binding: keep following the model (e.g. "Stop plotting" on a chart)
                    checked = Qt.binding(() => modelData.tracked)
                }
            }
        }

        // Math channels: signals derived from others with an expression
        RowLayout {
            Layout.fillWidth: true
            Label { text: qsTr("Math channels"); font.bold: true; Layout.fillWidth: true; Layout.maximumWidth: Infinity }
            Button {
                text: qsTr("Add…")
                flat: true
                onClicked: { mathDialog.edit("", "", ""); mathDialog.open() }
            }
        }
        Repeater {
            model: root.view.math_channels
            RowLayout {
                required property var modelData
                spacing: 4
                Layout.fillWidth: true
                Label {
                    text: `${modelData.name} = ${modelData.expression}` + (modelData.unit ? ` [${modelData.unit}]` : "")
                    elide: Text.ElideRight
                    font.pixelSize: 12
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                    ToolTip.visible: mathHover.hovered
                    ToolTip.text: text
                    HoverHandler { id: mathHover }
                }
                ToolButton {
                    text: "✎"
                    onClicked: { mathDialog.edit(modelData.name, modelData.expression, modelData.unit); mathDialog.open() }
                }
                ToolButton { text: "✕"; onClicked: root.view.remove_math_channel(modelData.name) }
            }
        }
    }

    ColumnLayout {
        SplitView.fillWidth: true
        spacing: 8
        clip: true

        // Time axis and tools; they wrap onto another line when the window is narrow, rather than being shortened
        Flow {
            spacing: 8
            Layout.fillWidth: true
            Layout.leftMargin: 4
            Layout.rightMargin: 4
            Label { text: qsTr("Live window"); height: windowBox.height; verticalAlignment: Text.AlignVCenter }
            ComboBox {
                id: windowBox
                model: root.view.windows
                currentIndex: root.view.windows.indexOf(root.view.window)
                displayText: qsTr("%1 s").arg(currentValue)
                onActivated: root.view.set_window(currentValue)
            }
            Button {
                text: root.view.follow ? qsTr("● Live") : qsTr("Live")
                highlighted: root.view.follow
                ToolTip.visible: hovered
                ToolTip.text: qsTr("Follow the newest values (double click a chart)")
                onClicked: root.view.follow_live()
            }
            Button {
                text: qsTr("Fit all")
                enabled: root.connection.tracked_signals.length > 0
                ToolTip.visible: hovered
                ToolTip.text: qsTr("Show everything recorded for the plotted signals")
                onClicked: root.view.fit_all()
            }
            Label {
                text: root.view.range_text
                color: Theme.muted
                font.pixelSize: 12
                height: windowBox.height
                verticalAlignment: Text.AlignVCenter
            }
            Button {
                text: qsTr("Clear cursors")
                visible: root.view.has_cursors
                onClicked: root.view.clear_cursors()
            }
            Button {
                text: root.view.has_overlay ? qsTr("● Overlay") : qsTr("Overlay log…")
                highlighted: root.view.has_overlay
                enabled: root.connection.tracked_signals.length > 0
                ToolTip.visible: hovered
                ToolTip.text: qsTr("Draw the plotted signals of a recorded log over the live data, aligned on a trigger")
                onClicked: root.view.has_overlay ? overlayMenu.popup() : overlayDialog.open()
                Menu {
                    id: overlayMenu
                    MenuItem { text: qsTr("Align again"); onTriggered: root.view.realign_overlay() }
                    MenuItem { text: qsTr("Load another log…"); onTriggered: overlayDialog.open() }
                    MenuItem { text: qsTr("Remove the overlay"); onTriggered: root.view.clear_overlay() }
                }
            }
            Button {
                text: qsTr("Export CSV…")
                enabled: root.connection.tracked_signals.length > 0
                onClicked: exportDialog.open()
            }
        }

        Label {
            visible: root.status.length > 0
            text: root.status
            color: Theme.muted
            Layout.leftMargin: 4
        }
        Label {
            visible: root.view.overlay_status.length > 0
            text: root.view.overlay_status
            color: Theme.muted
            elide: Text.ElideRight
            Layout.leftMargin: 4
            Layout.fillWidth: true
            Layout.maximumWidth: Infinity
        }

        ScrollView {
            id: plotScroll
            clip: true
            Layout.fillWidth: true
            Layout.fillHeight: true

            Column {
                width: plotScroll.availableWidth
                spacing: 8

                Label {
                    visible: root.connection.tracked_signals.length === 0
                    text: qsTr("No signals selected")
                    padding: 8
                }

                Repeater {
                    model: root.view.charts
                    Rectangle {
                        id: chart
                        required property var modelData
                        required property int index
                        width: parent.width
                        height: 230
                        radius: Theme.smallRadius
                        color: Theme.alpha(Theme.cardAlt, 0.5)
                        border.color: Theme.alpha(Theme.border, 0.6)

                        ColumnLayout {
                            anchors.fill: parent
                            anchors.margins: 6
                            spacing: 2

                            // Legend: one chip per signal, its menu moves it to another chart
                            RowLayout {
                                spacing: 6
                                Layout.fillWidth: true
                                Repeater {
                                    model: chart.modelData
                                    Button {
                                        id: chip
                                        required property string modelData
                                        flat: true
                                        padding: 4
                                        horizontalPadding: 8
                                        contentItem: RowLayout {
                                            spacing: 6
                                            Rectangle {
                                                width: 10
                                                height: 10
                                                radius: 5
                                                color: root.colors[root.view.color_index(chip.modelData) % root.colors.length]
                                            }
                                            Label {
                                                text: chip.modelData
                                                color: Theme.text
                                                font.pixelSize: 12
                                                elide: Text.ElideRight
                                                Layout.maximumWidth: 260
                                            }
                                            Chevron { width: 12; height: 12; color: Theme.muted }
                                        }
                                        onClicked: chipMenu.popup()
                                        Menu {
                                            id: chipMenu
                                            MenuItem {
                                                text: qsTr("Show in its own chart")
                                                enabled: chart.modelData.length > 1
                                                onTriggered: root.view.move_to_chart(chip.modelData, -1)
                                            }
                                            Instantiator {
                                                model: root.view.charts.length
                                                delegate: MenuItem {
                                                    required property int index
                                                    text: qsTr("Move to chart %1 (%2)").arg(index + 1)
                                                        .arg(root.view.charts[index] ? root.view.charts[index].join(", ") : "")
                                                    visible: index !== chart.index
                                                    height: visible ? implicitHeight : 0
                                                    onTriggered: root.view.move_to_chart(chip.modelData, index)
                                                }
                                                onObjectAdded: (index, object) => chipMenu.insertItem(1 + index, object)
                                                onObjectRemoved: (index, object) => chipMenu.removeItem(object)
                                            }
                                            MenuSeparator {}
                                            MenuItem {
                                                text: qsTr("Limits and alarm…")
                                                onTriggered: { limitsDialog.edit(chip.modelData); limitsDialog.open() }
                                            }
                                            MenuItem {
                                                text: qsTr("Pin to the dashboard")
                                                onTriggered: root.status = root.connection.dashboard.pin_signal(chip.modelData, "sparkline")
                                                    || qsTr("Pinned %1 to the dashboard").arg(chip.modelData)
                                            }
                                            MenuSeparator {}
                                            MenuItem {
                                                text: qsTr("Stop plotting")
                                                onTriggered: root.connection.untrack_key(chip.modelData)
                                            }
                                        }
                                    }
                                }
                                Item { Layout.fillWidth: true }
                                CheckBox {
                                    visible: chart.modelData.length > 1
                                    text: qsTr("X–Y")
                                    checked: plot.xy
                                    onToggled: root.view.set_xy(chart.index, checked)
                                    ToolTip.visible: hovered
                                    ToolTip.text: qsTr("Plot the other signals against the first one (e.g. torque against speed)")
                                }
                                CheckBox {
                                    visible: chart.modelData.length > 1 && !plot.xy
                                    text: qsTr("Separate scales")
                                    checked: plot.separate_scales
                                    onToggled: root.view.set_separate_scales(chart.index, checked)
                                }
                            }

                            SignalPlot {
                                id: plot
                                Layout.fillWidth: true
                                Layout.fillHeight: true
                                view: root.view
                                keys: chart.modelData
                                separate_scales: root.view.charts && root.view.separate_scales(chart.index)
                                xy: root.view.charts && root.view.xy(chart.index)
                                palette: root.colors
                                text_color: Theme.muted
                                grid_color: Theme.border
                                cursor_color: Theme.warning
                                alarm_color: Theme.danger
                                box_color: Theme.card
                                // The values under the mouse, not while panning
                                hover_x: plotHover.hovered && !panHandler.active ? plotHover.point.position.x : -1

                                // Wheel: zoom around the mouse; drag: pan; click: cursor 1, Shift+click or right
                                // click: cursor 2; double click: back to live
                                WheelHandler {
                                    enabled: !plot.xy
                                    acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
                                    onWheel: event => root.view.zoom(event.angleDelta.y > 0 ? 0.8 : 1.25, plot.time_at(point.position.x))
                                }
                                DragHandler {
                                    id: panHandler
                                    enabled: !plot.xy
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
                                    enabled: !plot.xy
                                    acceptedButtons: Qt.LeftButton | Qt.RightButton
                                    onTapped: (eventPoint, button) => root.view.set_cursor(
                                        button === Qt.RightButton || (point.modifiers & Qt.ShiftModifier) ? 1 : 0,
                                        plot.time_at(eventPoint.position.x))
                                    onDoubleTapped: root.view.follow_live()
                                }
                                HoverHandler {
                                    id: plotHover
                                    cursorShape: panHandler.active ? Qt.ClosedHandCursor : Qt.CrossCursor
                                }
                            }
                        }
                    }
                }
            }
        }

        // Values at the cursors and statistics between them
        Card {
            visible: root.connection.tracked_signals.length > 0
            padding: 10
            Layout.fillWidth: true
            Layout.preferredHeight: 76 + root.view.readout.length * 24

            ColumnLayout {
            anchors.fill: parent
            spacing: 6

            Label {
                text: root.view.has_cursors
                    ? [root.view.cursor_times.c1 ? `C1 ${root.view.cursor_times.c1} s` : "",
                       root.view.cursor_times.c2 ? `C2 ${root.view.cursor_times.c2} s` : "",
                       root.view.cursor_times.delta ? `Δt ${root.view.cursor_times.delta}` : ""].filter(t => t).join("     ")
                    : qsTr("Click a chart to set cursor C1, Shift+click or right click for C2; wheel zooms, dragging pans")
                color: root.view.has_cursors ? Theme.warning : Theme.muted
                font.pixelSize: 12
                elide: Text.ElideRight
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }

            GridLayout {
                Layout.fillWidth: true
                columns: 9
                columnSpacing: 16
                rowSpacing: 2

                Repeater {
                    model: [qsTr("Signal"), "C1", "C2", qsTr("Δ (C2 − C1)"),
                            root.view.cursor_times.delta ? qsTr("Min (C1–C2)") : qsTr("Min (visible)"),
                            qsTr("Max"), qsTr("Mean"), qsTr("Values"), qsTr("Limits")]
                    Label {
                        required property string modelData
                        text: modelData
                        color: Theme.muted
                        font.bold: true
                        font.pixelSize: 12
                    }
                }
                Repeater {
                    model: root.view.readout
                    delegate: Repeater {
                        id: readoutRow
                        required property var modelData
                        model: [
                            modelData.key + (modelData.unit ? ` [${modelData.unit}]` : ""),
                            root.format(modelData.c1), root.format(modelData.c2), root.format(modelData.delta),
                            root.format(modelData.minimum), root.format(modelData.maximum), root.format(modelData.mean),
                            String(modelData.count),
                            modelData.alarm ? qsTr("⚠ outside") + (modelData.violations ? ` (${modelData.violations}×)` : "")
                                : modelData.violations ? qsTr("%1× outside").arg(modelData.violations) : ""
                        ]
                        Label {
                            required property string modelData
                            required property int index
                            text: modelData
                            color: index === 0 ? root.colors[readoutRow.modelData.color % root.colors.length]
                                 : index === 8 ? Theme.danger : Theme.text
                            font.family: index === 0 ? Qt.application.font.family : "monospace"
                            font.pixelSize: 12
                            horizontalAlignment: index === 0 ? Text.AlignLeft : Text.AlignRight
                            elide: index === 0 ? Text.ElideRight : Text.ElideNone
                            Layout.fillWidth: index === 0
                            Layout.maximumWidth: Infinity
                            Layout.minimumWidth: index === 0 ? 60 : implicitWidth
                        }
                    }
                }
            }
            }
        }
    }

    // A math channel: name = expression
    Dialog {
        id: mathDialog
        title: qsTr("Math channel")
        modal: true
        anchors.centerIn: Overlay.overlay
        width: Math.min(480, Overlay.overlay.width - 48)
        standardButtons: Dialog.Ok | Dialog.Cancel
        property string error: ""
        function edit(name, expression, unit) {
            nameField.text = name
            expressionField.text = expression
            unitField.text = unit
            error = ""
        }
        onAccepted: {
            error = root.view.add_math_channel(nameField.text, expressionField.text, unitField.text)
            if (error)
                Qt.callLater(mathDialog.open)
        }
        ColumnLayout {
            spacing: 8
            width: mathDialog.availableWidth
            GridLayout {
                columns: 2
                columnSpacing: 12
                Label { text: qsTr("Name") }
                TextField { id: nameField; placeholderText: qsTr("e.g. speed_kmh"); Layout.fillWidth: true }
                Label { text: qsTr("Expression") }
                TextField { id: expressionField; placeholderText: qsTr("e.g. EngineData.EngineSpeed * 0.12"); Layout.fillWidth: true }
                Label { text: qsTr("Unit") }
                TextField { id: unitField; Layout.fillWidth: true }
            }
            Label {
                text: qsTr("Signals as Message.Signal, or sig(\"1A0[16|8@1+]\") for bit fields; other math channels by name. "
                           + "+ − * / ** and comparisons; abs, sqrt, exp, log, sin, cos, min(a, b), max(a, b), "
                           + "clip(x, low, high), where(condition, a, b); der(x) derivative per second, integ(x) integral, "
                           + "lowpass(x, seconds), avg(x, samples).")
                wrapMode: Text.Wrap
                color: Theme.muted
                font.pixelSize: 12
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
            Label {
                visible: mathDialog.error.length > 0
                text: mathDialog.error
                color: Theme.danger
                wrapMode: Text.Wrap
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
        }
    }

    // Limit lines of a signal: out-of-range spans are shaded, the readout shows an alarm
    Dialog {
        id: limitsDialog
        title: qsTr("Limits of %1").arg(key)
        modal: true
        anchors.centerIn: Overlay.overlay
        width: Math.min(340, Overlay.overlay.width - 48)
        standardButtons: Dialog.Ok | Dialog.Cancel
        property string key: ""
        property var limits: ({})
        property string error: ""
        function edit(signalKey) {
            key = signalKey
            limits = root.view.limits(signalKey)
            lowField.text = String(limits.low)
            highField.text = String(limits.high)
            error = ""
        }
        onAccepted: {
            error = root.view.set_limits(key, lowField.text, highField.text)
            if (error)
                Qt.callLater(limitsDialog.open)
        }
        ColumnLayout {
            spacing: 8
            width: limitsDialog.availableWidth
            GridLayout {
                columns: 2
                columnSpacing: 12
                Label { text: qsTr("Low") }
                TextField { id: lowField; placeholderText: qsTr("none"); Layout.fillWidth: true }
                Label { text: qsTr("High") }
                TextField { id: highField; placeholderText: qsTr("none"); Layout.fillWidth: true }
            }
            Button {
                visible: String(limitsDialog.limits.database_low) !== "" || String(limitsDialog.limits.database_high) !== ""
                text: qsTr("Use the database range (%1 … %2)").arg(limitsDialog.limits.database_low).arg(limitsDialog.limits.database_high)
                onClicked: {
                    lowField.text = String(limitsDialog.limits.database_low)
                    highField.text = String(limitsDialog.limits.database_high)
                }
            }
            Button {
                text: qsTr("No limits")
                onClicked: { lowField.text = ""; highField.text = "" }
            }
            Label {
                visible: limitsDialog.error.length > 0
                text: limitsDialog.error
                color: Theme.danger
            }
        }
    }

    // Overlay of a recorded log
    Dialog {
        id: overlayDialog
        title: qsTr("Overlay a recorded log")
        modal: true
        anchors.centerIn: Overlay.overlay
        width: Math.min(460, Overlay.overlay.width - 48)
        standardButtons: Dialog.Ok | Dialog.Cancel
        onAccepted: if (overlayFile.text) root.view.load_overlay(overlayFile.text, triggerField.text)
        ColumnLayout {
            spacing: 8
            width: overlayDialog.availableWidth
            RowLayout {
                Layout.fillWidth: true
                TextField {
                    id: overlayFile
                    placeholderText: qsTr("Log file")
                    readOnly: true
                    Layout.fillWidth: true
                }
                Button { text: qsTr("Browse…"); onClicked: overlayChooser.open() }
            }
            TextField {
                id: triggerField
                placeholderText: qsTr("Trigger (optional), e.g. 7E8 data[1] == 0x50 or EngineData.EngineSpeed > 3000")
                Layout.fillWidth: true
            }
            Label {
                text: qsTr("The log's first frame matching the trigger is placed on the newest matching frame of the live trace; "
                           + "without a trigger, or before it happened live, the log starts at the start of the session. "
                           + "Align again from the Overlay menu once the trigger happened.")
                wrapMode: Text.Wrap
                color: Theme.muted
                font.pixelSize: 12
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
        }
    }

    FileChooser {
        id: overlayChooser
        title: qsTr("Log file to overlay")
        fileMode: FileChooser.OpenFile
        nameFilters: connectionManager.log_file_filters
        onAccepted: overlayFile.text = selectedFile
    }

    FileChooser {
        id: exportDialog
        title: qsTr("Export plotted signals")
        fileMode: FileChooser.SaveFile
        nameFilters: [qsTr("CSV files (*.csv)")]
        defaultSuffix: "csv"
        onAccepted: root.status = root.view.export_csv(selectedFile, !root.view.follow)
    }
}
