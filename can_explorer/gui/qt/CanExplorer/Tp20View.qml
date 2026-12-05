import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0


// KWP2000 diagnostics and coding over VW TP 2.0 (Volkswagen-group modules, roughly 2000–2011), KWP2000 on ISO-TP
// (Mercedes, BMW, Volvo, PSA, Renault, Fiat, Toyota … of the same era) or K-Line: a channel to one module, the module
// scan, measuring blocks, coding records (KWP2000 or UDS) and raw requests. Names, transports, scaling and coding
// layouts come from a label file the user loads; none is built in.
ColumnLayout {
    id: root
    required property var connection
    readonly property var tp20: connection.tp20
    readonly property bool ready: connection.connected && !tp20.busy
    readonly property bool isotp: tp20.transport === "isotp"

    function report(error) {
        errorLabel.text = error || ""
    }

    spacing: 4

    // Channel and labels
    RowLayout {
        Layout.fillWidth: true
        Layout.margins: 4
        spacing: 6
        Label { text: qsTr("KWP2000 & coding"); font.bold: true }
        ComboBox {
            id: transportBox
            objectName: "kwpTransport"
            model: root.tp20.transports
            textRole: "name"
            valueRole: "key"
            currentIndex: Math.max(0, root.tp20.transports.findIndex(t => t.key === root.tp20.transport))
            enabled: !root.tp20.channel_open && !root.tp20.scanning
            Layout.preferredWidth: 190
            ToolTip.visible: hovered
            ToolTip.text: qsTr("How the module is reached: VW TP 2.0 or KWP2000 on ISO-TP (CAN), K-Line, or VW KW1281 (K-Line, plain cable)")
            onActivated: index => {
                const error = root.tp20.set_transport(root.tp20.transports[index].key)
                root.report(error)
                if (!error) {
                    addressesField.text = root.tp20.default_targets
                    sessionField.text = root.tp20.transport === "tp20" ? "89" : ""
                    moduleField.text = root.tp20.transport === "kline" ? "33" : (root.isotp ? "" : "01")
                }
            }
        }
        Label { text: root.isotp ? qsTr("Label key") : qsTr("Module") }
        TextField {
            id: moduleField
            text: root.tp20.transport === "kline" ? "33" : (root.isotp ? "" : "01")
            enabled: !root.tp20.channel_open
            Layout.preferredWidth: 50
            ToolTip.visible: hovered
            ToolTip.text: root.tp20.transport === "tp20"
                          ? qsTr("The module's logical address, hex (01 is the engine)")
                          : root.tp20.kw1281
                          ? qsTr("The module's address, hex 00-7F (01 engine, 17 instrument cluster)")
                          : root.isotp
                            ? qsTr("Optional: the module's key in the label file, hex; its transport entry gives the identifiers")
                            : qsTr("The module's K-Line target address, hex (33: all OBD modules, functional)")
        }
        Label { text: qsTr("Request"); visible: root.isotp }
        TextField {
            id: requestField
            visible: root.isotp
            enabled: !root.tp20.channel_open
            placeholderText: "7E0"
            Layout.preferredWidth: 90
            ToolTip.visible: hovered
            ToolTip.text: qsTr("The identifier the tester sends on, hex; 6F1:12 adds an extended-addressing byte")
        }
        Label { text: qsTr("Response"); visible: root.isotp }
        TextField {
            id: responseField
            visible: root.isotp
            enabled: !root.tp20.channel_open
            placeholderText: "7E8"
            Layout.preferredWidth: 90
            ToolTip.visible: hovered
            ToolTip.text: qsTr("The identifier the module answers on, hex")
        }
        Label { text: qsTr("Session") }
        TextField {
            id: sessionField
            text: root.tp20.transport === "tp20" ? "89" : ""
            enabled: !root.tp20.channel_open && !root.tp20.kw1281
            Layout.preferredWidth: 50
            ToolTip.visible: hovered
            ToolTip.text: qsTr("StartDiagnosticSession sent after opening the channel, hex; empty: none")
        }
        Button {
            text: root.tp20.channel_open ? qsTr("Close channel") : qsTr("Open channel")
            enabled: root.connection.connected && !root.tp20.busy && !root.tp20.scanning
            onClicked: {
                if (root.tp20.channel_open)
                    root.tp20.close_channel()
                else
                    root.report(root.tp20.open_channel(moduleField.text, sessionField.text, requestField.text, responseField.text))
            }
        }
        Label {
            text: root.tp20.channel_open
                  ? (root.tp20.module_name ? `${root.tp20.module_name} — ` : "") + root.tp20.channel_text
                  : (root.connection.connected ? qsTr("No channel") : qsTr("Connect first"))
            color: Theme.muted
            elide: Text.ElideRight
            Layout.fillWidth: true
            Layout.maximumWidth: Infinity
        }
        Button {
            text: root.tp20.labels_name ? qsTr("Labels: %1").arg(root.tp20.labels_name) : qsTr("Load labels…")
            ToolTip.visible: hovered
            ToolTip.text: qsTr("A JSON label file with module names, measuring-block formulas and coding records")
            onClicked: labelsDialog.open()
        }
        Button {
            text: "✕"
            flat: true
            visible: root.tp20.labels_name !== ""
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Unload the label file")
            onClicked: root.tp20.unload_labels()
        }
    }

    Label {
        id: errorLabel
        visible: text !== ""
        color: Theme.danger
        wrapMode: Text.WrapAnywhere
        Layout.fillWidth: true
        Layout.maximumWidth: Infinity
        Layout.leftMargin: 4
    }
    Label {
        visible: root.tp20.error !== ""
        text: root.tp20.error
        color: Theme.warning
        wrapMode: Text.WrapAnywhere
        Layout.fillWidth: true
        Layout.maximumWidth: Infinity
        Layout.leftMargin: 4
    }

    TabBar {
        id: tabs
        objectName: "tp20Tabs"
        Layout.fillWidth: true
        TabButton { text: qsTr("Modules") }
        TabButton { text: qsTr("Measuring blocks") }
        TabButton { text: qsTr("Coding") }
        TabButton { text: qsTr("Requests") }
    }

    StackLayout {
        Layout.fillWidth: true
        Layout.fillHeight: true
        currentIndex: tabs.currentIndex

        // Module scan
        ColumnLayout {
            RowLayout {
                Layout.fillWidth: true
                Layout.margins: 4
                spacing: 6
                Label { text: root.isotp ? qsTr("Identifiers") : qsTr("Addresses") }
                TextField {
                    id: addressesField
                    text: root.tp20.default_targets
                    Layout.preferredWidth: 160
                    ToolTip.visible: hovered
                    ToolTip.text: root.isotp
                                  ? qsTr("Request identifiers, hex: 7E0-7E7 (answers on +8), or pairs like 7E0/7E8, 6F1:12/612:F1")
                                  : root.tp20.transport === "kline"
                                    ? qsTr("Target addresses, hex, e.g. 10, 17 — each needs a K-Line initialisation, so keep the list short")
                                    : root.tp20.kw1281
                                    ? qsTr("Module addresses, hex, e.g. 01, 17 — each needs a wake-up of a few seconds, so keep the list short")
                                    : qsTr("Hex ranges and addresses, e.g. 01-FF or 01, 17, 56")
                }
                Label { text: qsTr("Identification") }
                TextField {
                    id: identificationField
                    placeholderText: qsTr("option, hex (optional)")
                    Layout.preferredWidth: 150
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Ask each module found for ReadECUIdentification with this option, after the session above")
                }
                Button {
                    text: root.tp20.scanning ? qsTr("Stop") : qsTr("Scan")
                    enabled: root.connection.connected && !root.tp20.channel_open && !root.tp20.busy
                    onClicked: {
                        if (root.tp20.scanning)
                            root.tp20.stop_scan()
                        else
                            root.report(root.tp20.scan(addressesField.text, identificationField.text, sessionField.text))
                    }
                }
                Label {
                    text: root.tp20.scan_progress
                    color: Theme.muted
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                    elide: Text.ElideRight
                }
            }
            Label {
                text: root.tp20.transport === "tp20"
                      ? qsTr("Close the channel to scan. Each address gets a channel setup, closed again; click a module to use it.")
                      : qsTr("Close the channel to scan. Each target gets a TesterPresent; any answer means a module is there. Click a module to use it.")
                color: Theme.muted
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
                Layout.leftMargin: 4
            }
            ListView {
                id: scanList
                clip: true
                Layout.fillWidth: true
                Layout.fillHeight: true
                ScrollBar.vertical: ScrollBar {}
                model: root.tp20.scan_results
                delegate: ItemDelegate {
                    required property var modelData
                    width: scanList.width
                    font.family: "monospace"
                    text: (modelData.address ? `0x${modelData.address}  ` : "") + `${modelData.name || "—"}  `
                          + (modelData.tester_transmits_on ? `${modelData.tester_transmits_on}/${modelData.module_transmits_on}  ` : "")
                          + (modelData.identification_text || "")
                          + (modelData.error ? `  ${modelData.error}` : "")
                    enabled: !root.tp20.channel_open
                    onClicked: {
                        moduleField.text = modelData.address
                        if (modelData.request) {
                            requestField.text = modelData.request
                            responseField.text = modelData.response
                        }
                    }
                }
            }
        }

        // Measuring blocks
        ColumnLayout {
            RowLayout {
                Layout.fillWidth: true
                Layout.margins: 4
                spacing: 6
                Label { text: qsTr("Group") }
                TextField {
                    id: groupField
                    text: "1"
                    Layout.preferredWidth: 60
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Measuring-block group, 0-255 (decimal)")
                    onAccepted: root.report(root.tp20.read_group(text))
                }
                Button {
                    text: qsTr("Read")
                    enabled: root.ready && root.tp20.channel_open && !root.tp20.live
                    onClicked: root.report(root.tp20.read_group(groupField.text))
                }
                Switch {
                    text: qsTr("Live")
                    checked: root.tp20.live
                    enabled: root.tp20.channel_open
                    onToggled: root.report(root.tp20.set_live(checked, groupField.text))
                }
                Item { Layout.fillWidth: true }
                Label {
                    text: root.tp20.block.group !== undefined ? qsTr("Group %1").arg(root.tp20.block.group) : ""
                    color: Theme.muted
                }
            }
            ListView {
                id: valueList
                clip: true
                Layout.fillWidth: true
                Layout.fillHeight: true
                ScrollBar.vertical: ScrollBar {}
                model: root.tp20.block.values || []
                delegate: ItemDelegate {
                    required property var modelData
                    required property int index
                    width: valueList.width
                    contentItem: RowLayout {
                        Label {
                            text: modelData.name || qsTr("Value %1").arg(index + 1)
                            Layout.preferredWidth: 240
                            elide: Text.ElideRight
                        }
                        Label {
                            text: modelData.error ? modelData.error : modelData.text
                            color: modelData.error ? Theme.danger : Theme.text
                            font.family: "monospace"
                            Layout.fillWidth: true
                            Layout.maximumWidth: Infinity
                            elide: Text.ElideRight
                        }
                    }
                    ToolTip.visible: hovered
                    ToolTip.text: modelData.raw
                }
            }
            Label {
                visible: !!root.tp20.block.unparsed
                text: qsTr("Unparsed: %1").arg(root.tp20.block.unparsed || "")
                color: Theme.warning
                font.family: "monospace"
                Layout.leftMargin: 4
            }
            Label {
                text: qsTr("Without a label file the values are raw: formula byte, a and b.")
                color: Theme.muted
                Layout.leftMargin: 4
                visible: root.tp20.labels_name === ""
            }
        }

        // Coding
        ColumnLayout {
            RowLayout {
                Layout.fillWidth: true
                Layout.margins: 4
                spacing: 6
                Label { text: qsTr("Record") }
                ComboBox {
                    id: recordBox
                    model: root.tp20.coding_records
                    Layout.preferredWidth: 200
                    enabled: count > 0
                }
                Label { text: qsTr("or identifier") }
                TextField {
                    id: locationField
                    placeholderText: qsTr("9A or uds:0600")
                    Layout.preferredWidth: 120
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Read a record the label file does not describe, as raw bytes: a KWP2000 local identifier (9A) or a UDS data identifier (uds:0600)")
                }
                Button {
                    text: qsTr("Read")
                    enabled: root.ready && root.tp20.channel_open
                    onClicked: root.report(root.tp20.read_coding(recordBox.currentText || "", locationField.text))
                }
                Label {
                    text: root.tp20.coding_record
                    color: Theme.muted
                    elide: Text.ElideRight
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                }
            }
            ListView {
                id: fieldList
                clip: true
                spacing: 2
                Layout.fillWidth: true
                Layout.fillHeight: true
                ScrollBar.vertical: ScrollBar {}
                model: root.tp20.coding_fields
                delegate: Frame {
                    required property var modelData
                    width: fieldList.width - 12
                    x: 4
                    padding: 4
                    RowLayout {
                        width: parent.width
                        Label {
                            text: modelData.name + (modelData.changed ? " ●" : "")
                            color: modelData.changed ? Theme.accent : Theme.text
                            Layout.preferredWidth: 220
                            elide: Text.ElideRight
                            ToolTip.visible: modelData.description !== "" && hoverHandler.hovered
                            ToolTip.text: modelData.description
                            HoverHandler { id: hoverHandler }
                        }
                        Label {
                            text: modelData.location
                            color: Theme.muted
                            Layout.preferredWidth: 130
                        }
                        ComboBox {
                            visible: modelData.options.length > 0
                            Layout.preferredWidth: 260
                            model: modelData.options
                            textRole: "text"
                            currentIndex: modelData.options.findIndex(option => option.value === modelData.value)
                            displayText: currentIndex < 0 ? `${modelData.value}` : currentText
                            onActivated: index => root.report(root.tp20.set_field(modelData.name, modelData.options[index].value))
                        }
                        SpinBox {
                            visible: modelData.options.length === 0 && !modelData.wide
                            from: 0
                            to: modelData.wide ? 0 : modelData.maximum
                            value: modelData.wide ? 0 : modelData.value
                            editable: true
                            onValueModified: root.report(root.tp20.set_field(modelData.name, value))
                        }
                        TextField {
                            visible: modelData.options.length === 0 && modelData.wide
                            text: `${modelData.value}`
                            font.family: "monospace"
                            Layout.preferredWidth: 160
                            ToolTip.visible: hovered
                            ToolTip.text: qsTr("0-%1, decimal or 0x hex; Enter applies").arg(modelData.maximum)
                            onAccepted: root.report(root.tp20.set_field_text(modelData.name, text))
                        }
                        Item { Layout.fillWidth: true }
                    }
                }
            }
            RowLayout {
                Layout.fillWidth: true
                Layout.margins: 4
                spacing: 6
                Label { text: qsTr("Bytes") }
                TextField {
                    id: bytesField
                    text: root.tp20.coding_hex
                    font.family: "monospace"
                    enabled: root.tp20.coding_hex !== ""
                    Layout.fillWidth: true
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Edit the record's bytes directly; Enter applies")
                    onAccepted: root.report(root.tp20.set_coding_bytes(text))
                }
                Button {
                    text: qsTr("Revert")
                    enabled: root.tp20.coding_modified
                    onClicked: root.tp20.revert_coding()
                }
                Button {
                    text: qsTr("Write…")
                    enabled: root.ready && root.tp20.channel_open && root.tp20.coding_modified
                    onClicked: confirmWrite.open()
                }
            }
            Label {
                visible: root.tp20.coding_original_hex !== ""
                text: qsTr("In the module: %1").arg(root.tp20.coding_original_hex)
                font.family: "monospace"
                color: Theme.muted
                Layout.leftMargin: 4
            }
            TextField {
                visible: root.tp20.coding_backup_hex !== ""
                readOnly: true
                selectByMouse: true
                text: qsTr("Backup before the last write: %1").arg(root.tp20.coding_backup_hex)
                font.family: "monospace"
                Layout.fillWidth: true
                Layout.leftMargin: 4
            }
            Label {
                visible: root.tp20.coding_status !== ""
                text: root.tp20.coding_status
                color: root.tp20.coding_status.indexOf("did not keep") >= 0 ? Theme.danger : Theme.success
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
                Layout.leftMargin: 4
            }
        }

        // Security access, raw requests and history
        ColumnLayout {
            RowLayout {
                visible: root.tp20.kw1281
                Layout.fillWidth: true
                Layout.margins: 4
                spacing: 6
                Label { text: qsTr("Login code") }
                TextField {
                    id: loginField
                    placeholderText: qsTr("decimal")
                    Layout.preferredWidth: 90
                }
                Label { text: qsTr("Workshop code") }
                TextField {
                    id: workshopField
                    text: "0"
                    Layout.preferredWidth: 90
                }
                Button {
                    text: qsTr("Login")
                    enabled: root.ready && root.tp20.channel_open
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("KW1281 Login (0x2B), needed before some adaptations and codings")
                    onClicked: root.report(root.tp20.login(loginField.text, workshopField.text))
                }
                Item { Layout.fillWidth: true }
                Button {
                    text: qsTr("Read fault codes")
                    enabled: root.ready && root.tp20.channel_open
                    onClicked: root.report(root.tp20.read_fault_codes())
                }
                Button {
                    text: qsTr("Clear fault codes")
                    enabled: root.ready && root.tp20.channel_open
                    onClicked: confirmClear.open()
                }
            }
            RowLayout {
                visible: !root.tp20.kw1281
                Layout.fillWidth: true
                Layout.margins: 4
                spacing: 6
                Label { text: qsTr("Security level") }
                TextField {
                    id: levelField
                    text: "01"
                    Layout.preferredWidth: 50
                }
                TextField {
                    id: keyField
                    placeholderText: qsTr("Key file (compute_key) or keystore:<entry>")
                    Layout.fillWidth: true
                }
                Button {
                    text: "…"
                    onClicked: keyDialog.open()
                }
                Button {
                    text: qsTr("Unlock")
                    enabled: root.ready && root.tp20.channel_open
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("SecurityAccess (0x27): request a seed, send compute_key(level, seed)")
                    onClicked: root.report(root.tp20.security_access(levelField.text, keyField.text))
                }
            }
            RowLayout {
                Layout.fillWidth: true
                Layout.margins: 4
                spacing: 6
                Label { text: qsTr("Raw request") }
                TextField {
                    id: rawField
                    placeholderText: root.tp20.kw1281 ? qsTr("KW1281 block: title and data, hex, e.g. 29 01") : qsTr("KWP2000 request, hex, e.g. 21 01")
                    Layout.fillWidth: true
                    onAccepted: root.report(root.tp20.raw_request(text))
                }
                Button {
                    text: qsTr("Send")
                    enabled: root.ready && root.tp20.channel_open
                    onClicked: root.report(root.tp20.raw_request(rawField.text))
                }
                Button {
                    text: qsTr("Clear")
                    flat: true
                    onClicked: root.tp20.clear_history()
                }
            }
            ListView {
                id: history
                clip: true
                spacing: 2
                Layout.fillWidth: true
                Layout.fillHeight: true
                ScrollBar.vertical: ScrollBar {}
                model: root.tp20.history
                onCountChanged: positionViewAtEnd()
                delegate: Frame {
                    required property var modelData
                    width: history.width - 12
                    x: 4
                    padding: 6
                    ColumnLayout {
                        width: parent.width
                        Label {
                            text: `→ ${modelData.request}   ${modelData.request_description}`
                            font.family: "monospace"
                            wrapMode: Text.WrapAnywhere
                            Layout.fillWidth: true
                            Layout.maximumWidth: Infinity
                        }
                        Label {
                            text: (modelData.response ? `← ${modelData.response}   ` : "") + modelData.description
                            font.family: "monospace"
                            color: modelData.positive ? Theme.success : Theme.danger
                            wrapMode: Text.WrapAnywhere
                            Layout.fillWidth: true
                            Layout.maximumWidth: Infinity
                        }
                    }
                }
            }
        }
    }

    Dialog {
        id: confirmWrite
        title: qsTr("Write the coding?")
        modal: true
        anchors.centerIn: Overlay.overlay
        standardButtons: Dialog.Ok | Dialog.Cancel
        width: Math.min(620, (Overlay.overlay ? Overlay.overlay.width : 620) - 40)
        ColumnLayout {
            width: parent.width
            Label {
                text: qsTr("This changes the configuration of the module (%1). The current record is read first and kept as the backup.").arg(root.tp20.channel_text)
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
            Repeater {
                model: root.tp20.coding_changes
                Label {
                    required property string modelData
                    text: modelData
                    font.family: "monospace"
                    wrapMode: Text.WrapAnywhere
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                }
            }
        }
        onAccepted: root.report(root.tp20.write_coding())
    }

    Dialog {
        id: confirmClear
        title: qsTr("Clear the fault codes?")
        modal: true
        anchors.centerIn: Overlay.overlay
        standardButtons: Dialog.Ok | Dialog.Cancel
        Label {
            text: qsTr("This clears the fault memory of the module (%1). Read and note the fault codes first.").arg(root.tp20.channel_text)
            wrapMode: Text.WordWrap
            width: Math.min(520, (Overlay.overlay ? Overlay.overlay.width : 520) - 60)
        }
        onAccepted: root.report(root.tp20.clear_fault_codes())
    }

    FileChooser {
        id: labelsDialog
        title: qsTr("Label file")
        fileMode: FileChooser.OpenFile
        nameFilters: [qsTr("Label files (*.json)"), qsTr("All files (*)")]
        onAccepted: root.report(root.tp20.load_labels(selectedFile))
    }
    FileChooser {
        id: keyDialog
        title: qsTr("Seed & key algorithm")
        fileMode: FileChooser.OpenFile
        nameFilters: [qsTr("Python files (*.py)"), qsTr("All files (*)")]
        onAccepted: keyField.text = selectedFile.toString()
    }
}
