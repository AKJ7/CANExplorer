import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0

// Stimulus and faults of one connection: signal generators driving database signals or simulation variables,
// fault injection rules changing the frames the application sends, protection faults breaking the E2E or SecOC of
// restbus messages, and an AUTOSAR NM node.
ScrollView {
    id: root
    required property var connection
    readonly property var bench: connection.bench
    clip: true
    contentWidth: availableWidth

    function parameters() {
        const values = {
            amplitude: Number(amplitudeField.text),
            offset: Number(offsetField.text),
            period: Number(periodField.text),
            phase: Number(phaseField.text),
            delay: Number(delayField.text),
            repetitions: repetitionsBox.value
        }
        if (extraField.text.trim()) {
            try {
                Object.assign(values, JSON.parse(extraField.text))
            } catch (error) {
                return null
            }
        }
        return values
    }

    ColumnLayout {
        width: root.availableWidth
        spacing: 12

        Label {
            Layout.fillWidth: true
            Layout.margins: 12
            wrapMode: Text.WordWrap
            color: Theme.muted
            text: qsTr("Generators drive database signals (sent by the restbus when it sends the message, else every cycle time) or simulation variables (var:name). Fault injection changes every frame this connection sends.")
        }

        // Signal generators
        GroupBox {
            title: qsTr("Signal generators")
            Layout.fillWidth: true
            Layout.leftMargin: 12
            Layout.rightMargin: 12

            ColumnLayout {
                anchors.fill: parent
                spacing: 8

                RowLayout {
                    spacing: 8
                    ComboBox {
                        id: targetBox
                        editable: true
                        model: root.bench.signal_targets
                        Layout.preferredWidth: 260
                        ToolTip.visible: hovered
                        ToolTip.text: qsTr("Message.Signal, or var:name for a simulation variable")
                    }
                    ComboBox {
                        id: kindBox
                        model: root.bench.waveforms
                        currentIndex: Math.max(0, root.bench.waveforms.indexOf("sine"))
                        onActivated: preview.refresh()
                    }
                    Label { text: qsTr("Amplitude"); color: Theme.muted }
                    TextField { id: amplitudeField; text: "1"; Layout.preferredWidth: 70; onTextEdited: preview.refresh() }
                    Label { text: qsTr("Offset"); color: Theme.muted }
                    TextField { id: offsetField; text: "0"; Layout.preferredWidth: 70; onTextEdited: preview.refresh() }
                    Label { text: qsTr("Period (s)"); color: Theme.muted }
                    TextField { id: periodField; text: "1"; Layout.preferredWidth: 60; onTextEdited: preview.refresh() }
                }
                RowLayout {
                    spacing: 8
                    Label { text: qsTr("Phase (°)"); color: Theme.muted }
                    TextField { id: phaseField; text: "0"; Layout.preferredWidth: 60; onTextEdited: preview.refresh() }
                    Label { text: qsTr("Delay (s)"); color: Theme.muted }
                    TextField { id: delayField; text: "0"; Layout.preferredWidth: 60; onTextEdited: preview.refresh() }
                    Label { text: qsTr("Repetitions"); color: Theme.muted }
                    SpinBox {
                        id: repetitionsBox
                        from: 0
                        to: 100000
                        editable: true
                        onValueModified: preview.refresh()
                        ToolTip.visible: hovered
                        ToolTip.text: qsTr("0: forever")
                    }
                    TextField {
                        id: extraField
                        Layout.fillWidth: true
                        placeholderText: qsTr("More, as JSON: {\"values\": [1, 2], \"points\": [[0, 0], [5, 100]], \"seed\": 1}")
                        onTextEdited: preview.refresh()
                    }
                    Button {
                        text: qsTr("Add")
                        onClicked: {
                            const values = root.parameters()
                            const error = values === null ? qsTr("The JSON is not valid")
                                                          : root.bench.add_generator(targetBox.editText, kindBox.currentText, JSON.stringify(values))
                            generatorStatus.text = error
                        }
                    }
                }

                Canvas {
                    id: preview
                    Layout.fillWidth: true
                    Layout.preferredHeight: 60
                    property var points: []
                    function refresh() {
                        const values = root.parameters()
                        points = values === null ? [] : root.bench.preview(kindBox.currentText, JSON.stringify(values))
                        requestPaint()
                    }
                    Component.onCompleted: refresh()
                    onPaint: {
                        const context = getContext("2d")
                        context.reset()
                        const finite = points.filter(value => isFinite(value))
                        if (finite.length < 2)
                            return
                        const low = Math.min.apply(null, finite), high = Math.max.apply(null, finite)
                        const span = high - low || 1
                        context.strokeStyle = Theme.accent
                        context.lineWidth = 2
                        context.beginPath()
                        let started = false
                        for (let index = 0; index < points.length; ++index) {
                            if (!isFinite(points[index])) { started = false; continue }
                            const x = index / (points.length - 1) * width
                            const y = height - 4 - (points[index] - low) / span * (height - 8)
                            if (started) context.lineTo(x, y); else context.moveTo(x, y)
                            started = true
                        }
                        context.stroke()
                    }
                }

                Repeater {
                    model: root.bench.generators
                    delegate: RowLayout {
                        required property var modelData
                        Layout.fillWidth: true
                        spacing: 8
                        Label { text: modelData.target; font.bold: true; Layout.preferredWidth: 260; elide: Text.ElideRight }
                        Label { text: modelData.kind; color: Theme.muted; Layout.preferredWidth: 110 }
                        Label { text: String(modelData.value); Layout.preferredWidth: 90 }
                        Pill {
                            visible: modelData.clamped > 0
                            text: qsTr("%1 clamped").arg(modelData.clamped)
                            tint: Theme.warning
                        }
                        Item { Layout.fillWidth: true }
                        Button { text: qsTr("Remove"); flat: true; onClicked: root.bench.remove_generator(modelData.name) }
                    }
                }

                RowLayout {
                    Label { id: generatorStatus; color: Theme.danger; Layout.fillWidth: true; wrapMode: Text.WordWrap }
                    Button {
                        text: root.bench.generators_running ? qsTr("Stop generators") : qsTr("Start generators")
                        highlighted: !root.bench.generators_running
                        onClicked: {
                            if (root.bench.generators_running)
                                root.bench.stop_generators()
                            else
                                generatorStatus.text = root.bench.start_generators()
                        }
                    }
                }
            }
        }

        // Fault injection
        GroupBox {
            title: qsTr("Fault injection")
            Layout.fillWidth: true
            Layout.leftMargin: 12
            Layout.rightMargin: 12

            ColumnLayout {
                anchors.fill: parent
                spacing: 8

                RowLayout {
                    spacing: 8
                    TextField { id: ruleName; placeholderText: qsTr("Name"); Layout.preferredWidth: 140 }
                    ComboBox { id: actionBox; model: root.bench.actions }
                    TextField {
                        id: selectorField
                        placeholderText: qsTr("Identifiers (100-1FF) or message")
                        Layout.preferredWidth: 200
                    }
                    TextField {
                        id: ruleParameters
                        Layout.fillWidth: true
                        placeholderText: qsTr("Parameters as JSON: {\"probability\": 0.1, \"delay\": 0.05, \"signal\": \"Counter\", \"seed\": 1}")
                    }
                    Button {
                        text: qsTr("Add rule")
                        onClicked: {
                            let rule = { name: ruleName.text || actionBox.currentText, action: actionBox.currentText, selector: selectorField.text }
                            try {
                                if (ruleParameters.text.trim())
                                    Object.assign(rule, JSON.parse(ruleParameters.text))
                                ruleStatus.text = root.bench.add_rule(JSON.stringify(rule))
                            } catch (error) {
                                ruleStatus.text = qsTr("The JSON is not valid")
                            }
                        }
                    }
                }

                Repeater {
                    model: root.bench.rules
                    delegate: RowLayout {
                        required property var modelData
                        Layout.fillWidth: true
                        spacing: 8
                        CheckBox {
                            checked: modelData.enabled
                            onToggled: root.bench.set_rule_enabled(modelData.name, checked)
                            ToolTip.visible: hovered
                            ToolTip.text: qsTr("Rules from a workspace start disabled")
                        }
                        Label { text: modelData.name; font.bold: true; Layout.preferredWidth: 140; elide: Text.ElideRight }
                        Label { text: modelData.action + " " + modelData.selector; Layout.preferredWidth: 220; elide: Text.ElideRight }
                        Label { text: modelData.state; color: Theme.muted; Layout.preferredWidth: 180 }
                        Label { text: qsTr("%1 of %2 changed").arg(modelData.applied).arg(modelData.matched) }
                        Item { Layout.fillWidth: true }
                        Button { text: qsTr("Remove"); flat: true; onClicked: root.bench.remove_rule(modelData.name) }
                    }
                }

                RowLayout {
                    Label { id: ruleStatus; color: Theme.danger; Layout.fillWidth: true; wrapMode: Text.WordWrap }
                    Button { text: qsTr("Remove all rules"); enabled: root.bench.rules.length > 0; onClicked: root.bench.clear_rules() }
                }
            }
        }

        // Protection faults
        GroupBox {
            title: qsTr("Break E2E / SecOC of restbus messages")
            Layout.fillWidth: true
            Layout.leftMargin: 12
            Layout.rightMargin: 12
            visible: root.bench.protected_messages.length > 0

            RowLayout {
                anchors.fill: parent
                spacing: 8
                ComboBox { id: protectedBox; model: root.bench.protected_messages; Layout.preferredWidth: 220 }
                ComboBox { id: faultBox; model: [qsTr("(protect correctly)")].concat(root.bench.fault_kinds); Layout.preferredWidth: 200 }
                Button {
                    text: qsTr("Apply")
                    onClicked: faultStatus.text = root.bench.set_protection_fault(protectedBox.currentText, faultBox.currentIndex === 0 ? "" : faultBox.currentText)
                }
                Label {
                    text: Object.keys(root.bench.faults).map(name => name + ": " + root.bench.faults[name]).join(", ")
                    color: Theme.warning
                }
                Label { id: faultStatus; color: Theme.danger; Layout.fillWidth: true }
            }
        }

        // Network management
        GroupBox {
            title: qsTr("AUTOSAR NM node")
            Layout.fillWidth: true
            Layout.leftMargin: 12
            Layout.rightMargin: 12
            Layout.bottomMargin: 12

            ColumnLayout {
                anchors.fill: parent
                RowLayout {
                    spacing: 8
                    Label { text: qsTr("Node"); color: Theme.muted }
                    TextField { id: nodeField; text: "21"; Layout.preferredWidth: 50 }
                    Label { text: qsTr("NM identifier"); color: Theme.muted }
                    TextField { id: nmIdField; text: "521"; Layout.preferredWidth: 70 }
                    Label { text: qsTr("Cycle (s)"); color: Theme.muted }
                    TextField { id: nmCycle; text: "0.5"; Layout.preferredWidth: 50 }
                    Label { text: qsTr("Timeout (s)"); color: Theme.muted }
                    TextField { id: nmTimeout; text: "2"; Layout.preferredWidth: 50 }
                    Button {
                        text: root.bench.nm_state ? qsTr("Stop node") : qsTr("Start node")
                        onClicked: {
                            if (root.bench.nm_state)
                                root.bench.nm_stop()
                            else
                                nmStatus.text = root.bench.nm_start(nodeField.text, nmIdField.text, Number(nmCycle.text), Number(nmTimeout.text))
                        }
                    }
                    Button { text: qsTr("Request network"); enabled: root.bench.nm_state !== ""; onClicked: root.bench.nm_request() }
                    Button { text: qsTr("Release network"); enabled: root.bench.nm_state !== ""; onClicked: root.bench.nm_release() }
                    Pill { visible: root.bench.nm_state !== ""; text: root.bench.nm_state; tint: Theme.accent }
                }
                Label { id: nmStatus; color: Theme.danger }
                Label { text: root.bench.nm_events.join("\n"); color: Theme.muted; font.family: "monospace" }
            }
        }
    }
}
