import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0


// Transmitting: raw bytes (identifier and data), or by signal (the interactive generator): rows of database
// messages edited by physical value or value-table text, sent once, cyclically, in bursts or on a key.
Card {
    id: root
    required property var connection
    readonly property var generator: connection.generator
    property bool signalMode: false
    property int expanded: -1  // The generator row whose signals are shown
    title: qsTr("Transmit")
    implicitHeight: 2 * padding + (signalMode ? 340 : 82)

    function send() {
        errorLabel.text = root.connection.send(
            idField.text, dataField.text, extendedBox.checked, fdBox.checked,
            periodicBox.checked ? periodBox.value : 0, hardwareBox.checked, headerBox.checked,
            brsBox.checked, esiBox.checked)
    }

    function report(error) {
        generatorError.text = error || ""
    }

    headerItems: [
        ButtonGroup { id: modeGroup },
        Button {
            text: qsTr("Bytes")
            checkable: true
            checked: !root.signalMode
            ButtonGroup.group: modeGroup
            onClicked: root.signalMode = false
        },
        Button {
            text: qsTr("Signals")
            checkable: true
            checked: root.signalMode
            ButtonGroup.group: modeGroup
            visible: !root.connection.is_lin
            onClicked: root.signalMode = true
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Send database messages edited by signal, with counters and checksums computed")
        }
    ]

    // Raw bytes
    RowLayout {
        anchors.fill: parent
        visible: !root.signalMode

        Label { text: qsTr("ID") }
        TextField {
            id: idField
            text: root.connection.is_lin ? "10" : "123"
            placeholderText: qsTr("hex")
            Layout.preferredWidth: 100
            onAccepted: root.send()
        }
        CheckBox { id: extendedBox; text: qsTr("Ext"); visible: !root.connection.is_lin }
        CheckBox {
            id: headerBox
            text: root.connection.is_lin ? qsTr("Header only") : qsTr("RTR")
            ToolTip.visible: hovered
            ToolTip.text: root.connection.is_lin
                ? qsTr("Send only the LIN header; the slave publishing the frame answers")
                : qsTr("Send a remote frame")
        }
        CheckBox {
            id: fdBox
            text: qsTr("FD")
            visible: root.connection.fd
        }
        CheckBox {
            id: brsBox
            text: "BRS"
            checked: true
            visible: root.connection.fd
            enabled: fdBox.checked
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Bit rate switch: send the data phase at the data bit rate. Untick to send it at the nominal bit rate")
        }
        CheckBox {
            id: esiBox
            text: "ESI"
            visible: root.connection.fd
            enabled: fdBox.checked
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Error state indicator: mark the frame as sent by an error passive node, e.g. for fault injection. Not every interface can set ESI on the frames it sends")
        }

        Label { text: qsTr("Data") }
        TextField {
            id: dataField
            text: "01 02 03 04"
            enabled: !headerBox.checked
            placeholderText: qsTr("hex bytes, e.g. 01 02 FF")
            Layout.fillWidth: true
            Layout.minimumWidth: 160
            onAccepted: root.send()
        }

        CheckBox { id: periodicBox; text: qsTr("Every") }
        SpinBox {
            id: periodBox
            enabled: periodicBox.checked
            from: 1
            to: 60000
            value: 100
            editable: true
        }
        Label { text: qsTr("ms") }
        // Frames of SecOC secured PDUs get a new freshness value and MAC (Security Manager), unless unticked
        CheckBox {
            text: "SecOC"
            visible: root.connection.secoc_protections.length > 0
            checked: root.connection.secure_transmit
            onToggled: root.connection.set_secure_transmit(checked)
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Secure the frames of SecOC secured PDUs: a new freshness value and MAC for every frame, with the Security Manager's key. Untick to send the data exactly as typed")
        }
        CheckBox {
            id: hardwareBox
            text: qsTr("HW timed")
            enabled: periodicBox.checked
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Let the interface schedule the frames. More precise, but they only appear in the trace when the bus echoes own messages.")
        }

        Button {
            text: periodicBox.checked ? qsTr("Start") : qsTr("Send")
            enabled: root.connection.connected
            onClicked: root.send()
        }
        Button {
            text: qsTr("Stop all (%1)").arg(root.connection.periodic_count)
            enabled: root.connection.periodic_count > 0
            onClicked: root.connection.stop_periodic()
        }
        Label {
            id: errorLabel
            color: Theme.danger
            visible: text.length > 0
        }
    }

    // By signal
    ColumnLayout {
        anchors.fill: parent
        visible: root.signalMode
        spacing: 6

        RowLayout {
            Layout.fillWidth: true
            ComboBox {
                id: messageBox
                editable: true
                model: root.generator.messages
                Layout.preferredWidth: 260
                onAccepted: addButton.clicked()
            }
            Button {
                id: addButton
                text: qsTr("Add message")
                enabled: root.generator.messages.length > 0
                onClicked: {
                    root.report(root.generator.add_row(messageBox.editText))
                    root.expanded = root.generator.rows.length - 1
                }
            }
            Label {
                visible: root.generator.messages.length === 0
                text: qsTr("Load a signal database to send messages by signal")
                color: Theme.muted
            }
            Label {
                id: generatorError
                color: Theme.danger
                visible: text.length > 0
                elide: Text.ElideRight
                Layout.fillWidth: true
            }
            Item { Layout.fillWidth: !generatorError.visible }
            Button {
                text: qsTr("Stop all (%1)").arg(root.connection.periodic_count)
                enabled: root.connection.periodic_count > 0
                onClicked: root.generator.stop_all()
            }
        }

        Label {
            visible: root.generator.problems.length > 0
            text: root.generator.problems.join("; ")
            color: Theme.warning
            elide: Text.ElideRight
            Layout.fillWidth: true
        }

        ListView {
            id: rowList
            clip: true
            spacing: 4
            model: root.generator.rows
            Layout.fillWidth: true
            Layout.fillHeight: true
            ScrollBar.vertical: ScrollBar {}

            delegate: ColumnLayout {
                id: generatorRow
                required property var modelData
                readonly property var row: modelData
                width: rowList.width
                spacing: 2

                RowLayout {
                    Layout.fillWidth: true
                    spacing: 6
                    ToolButton {
                        text: root.expanded === generatorRow.row.index ? "▾" : "▸"
                        onClicked: root.expanded = root.expanded === generatorRow.row.index ? -1 : generatorRow.row.index
                    }
                    Label {
                        text: `${generatorRow.row.title}  ${generatorRow.row.identifier}`
                        font.bold: true
                        Layout.preferredWidth: 200
                        elide: Text.ElideRight
                    }
                    ComboBox {
                        visible: generatorRow.row.pages.length > 0
                        model: generatorRow.row.pages.map(page => `${generatorRow.row.multiplexer} = ${page}`)
                        currentIndex: generatorRow.row.pages.indexOf(generatorRow.row.page)
                        onActivated: index => root.report(root.generator.set_page(generatorRow.row.index, generatorRow.row.pages[index]))
                        Layout.preferredWidth: 170
                    }
                    Label {
                        text: generatorRow.row.data
                        font.family: "monospace"
                        color: Theme.muted
                        elide: Text.ElideRight
                        Layout.fillWidth: true
                    }
                    Button {
                        text: qsTr("Send")
                        enabled: root.connection.connected
                        onClicked: root.report(root.generator.send_once(generatorRow.row.index))
                    }
                    SpinBox {
                        from: 1
                        to: 60000
                        value: generatorRow.row.cycle_ms
                        editable: true
                        onValueModified: root.report(root.generator.set_cycle(generatorRow.row.index, value))
                        Layout.preferredWidth: 110
                    }
                    Label { text: qsTr("ms") }
                    Button {
                        text: generatorRow.row.cycling ? qsTr("Stop") : qsTr("Cycle")
                        enabled: root.connection.connected || generatorRow.row.cycling
                        highlighted: generatorRow.row.cycling
                        onClicked: generatorRow.row.cycling ? root.generator.stop_cycle(generatorRow.row.index)
                                                            : root.report(root.generator.start_cycle(generatorRow.row.index))
                    }
                    SpinBox {
                        from: 1
                        to: 10000
                        value: generatorRow.row.burst
                        editable: true
                        onValueModified: root.report(root.generator.set_burst(generatorRow.row.index, value))
                        Layout.preferredWidth: 100
                    }
                    Button {
                        text: qsTr("Burst")
                        enabled: root.connection.connected
                        onClicked: root.report(root.generator.send_burst(generatorRow.row.index))
                        ToolTip.visible: hovered
                        ToolTip.text: qsTr("Send this many frames back to back, each built afresh")
                    }
                    TextField {
                        text: generatorRow.row.key
                        placeholderText: qsTr("key")
                        Layout.preferredWidth: 80
                        onEditingFinished: if (text !== generatorRow.row.key)
                            root.report(root.generator.set_key(generatorRow.row.index, text))
                        ToolTip.visible: hovered
                        ToolTip.text: qsTr("A key that sends this row while the window has focus, e.g. F5 or Ctrl+1")
                    }
                    ToolButton {
                        text: "✕"
                        onClicked: root.generator.remove_row(generatorRow.row.index)
                    }
                }

                Label {
                    visible: root.expanded === generatorRow.row.index && generatorRow.row.note !== ""
                    text: generatorRow.row.note
                    color: Theme.muted
                    Layout.leftMargin: 34
                }

                // The signals of the row (of its page)
                GridLayout {
                    visible: root.expanded === generatorRow.row.index
                    columns: 5
                    columnSpacing: 10
                    rowSpacing: 2
                    Layout.leftMargin: 34
                    Layout.fillWidth: true

                    Repeater {
                        model: root.expanded === generatorRow.row.index ? generatorRow.row.fields : []
                        delegate: RowLayout {
                            id: fieldRow
                            required property var modelData
                            readonly property var field: modelData
                            spacing: 6
                            Layout.columnSpan: 5
                            Label {
                                text: fieldRow.field.name
                                Layout.preferredWidth: 180
                                elide: Text.ElideRight
                                ToolTip.visible: fieldHover.hovered && fieldRow.field.comment !== ""
                                ToolTip.text: fieldRow.field.comment
                                HoverHandler { id: fieldHover }
                            }
                            ComboBox {
                                visible: fieldRow.field.choices.length > 0 && !fieldRow.field.computed
                                editable: true
                                model: fieldRow.field.choices
                                editText: fieldRow.field.value
                                Layout.preferredWidth: 180
                                onActivated: index => root.report(root.generator.set_value(
                                    generatorRow.row.index, fieldRow.field.name, fieldRow.field.choices[index]))
                                onAccepted: root.report(root.generator.set_value(
                                    generatorRow.row.index, fieldRow.field.name, editText))
                            }
                            TextField {
                                visible: fieldRow.field.choices.length === 0 || fieldRow.field.computed
                                enabled: !fieldRow.field.computed
                                text: fieldRow.field.value
                                Layout.preferredWidth: 180
                                onEditingFinished: if (text !== fieldRow.field.value)
                                    root.report(root.generator.set_value(generatorRow.row.index, fieldRow.field.name, text))
                            }
                            Label { text: fieldRow.field.unit; color: Theme.muted; Layout.preferredWidth: 50 }
                            Label { text: fieldRow.field.range; color: Theme.muted; Layout.preferredWidth: 150 }
                            ComboBox {
                                model: ["value", "counter", "checksum"]
                                displayText: ({ value: qsTr("value"), counter: qsTr("counter"), checksum: qsTr("checksum") })[fieldRow.field.role] || fieldRow.field.role
                                currentIndex: ["value", "counter", "checksum"].indexOf(fieldRow.field.role)
                                onActivated: index => root.report(root.generator.set_role(
                                    generatorRow.row.index, fieldRow.field.name, ["value", "counter", "checksum"][index]))
                                Layout.preferredWidth: 120
                                ToolTip.visible: hovered
                                ToolTip.text: qsTr("A counter counts for every frame; a checksum (CRC-8 SAE J1850 over the other bytes) is computed for every frame")
                            }
                        }
                    }
                }
            }
        }
    }
}
