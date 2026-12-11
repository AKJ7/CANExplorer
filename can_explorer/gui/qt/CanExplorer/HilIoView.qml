import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0


// HIL I/O: the I/O devices of a bench (NI-DAQmx, LabJack, Modbus TCP, aio_usb, simulated), opened under an alias.
// Simulation bindings read and write their channels as io:ALIAS/CHANNEL; outputs can be written and channels forced.
ColumnLayout {
    id: root
    readonly property var hil: connectionManager.hil_io
    readonly property string pageTitle: hil.summary

    function report(error) {
        errorLabel.text = error || ""
    }

    spacing: 6

    // Add a device
    RowLayout {
        Layout.fillWidth: true
        Layout.margins: 4

        Label { text: qsTr("Driver"); font.bold: true }
        ComboBox {
            id: driverBox
            model: root.hil.drivers
            textRole: "name"
            valueRole: "name"
            Layout.preferredWidth: 130
            ToolTip.visible: hovered
            ToolTip.text: currentIndex >= 0 ? root.hil.drivers[currentIndex].description : ""
        }
        ComboBox {
            id: foundBox
            editable: true
            model: root.hil.found.filter(entry => entry.driver === driverBox.currentValue && entry.device_id !== "")
            textRole: "device_id"
            Layout.preferredWidth: 200
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Device id: as found, or typed (Modbus: host or host:port; LabJack: ANY or a serial number)")
        }
        ToolButton {
            text: "⟳"
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Look for devices again")
            onClicked: root.hil.refresh_devices()
        }
        TextField {
            id: aliasField
            placeholderText: qsTr("alias, e.g. daq")
            Layout.preferredWidth: 110
            ToolTip.visible: hovered
            ToolTip.text: qsTr("The name bindings use: io:ALIAS/CHANNEL")
        }
        TextField {
            id: optionsField
            placeholderText: qsTr("options (JSON), e.g. {\"channels\": [...]}")
            Layout.fillWidth: true
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Driver options as JSON; LabJack and Modbus need their channel list (see the user guide)")
        }
        Button {
            text: qsTr("Open")
            highlighted: true
            enabled: !root.hil.busy && aliasField.text.length > 0
            onClicked: root.report(root.hil.open_device(aliasField.text, driverBox.currentValue,
                                                         foundBox.editText, optionsField.text))
        }
        BusyIndicator {
            running: root.hil.busy
            visible: running
            Layout.preferredHeight: 28
            Layout.preferredWidth: 28
        }
    }

    Label {
        readonly property var driver: driverBox.currentIndex >= 0 ? root.hil.drivers[driverBox.currentIndex] : null
        visible: driver !== null && (!driver.available || driver.experimental)
        text: driver === null ? "" : !driver.available ? qsTr("Not installed: needs %1").arg(driver.missing)
                                    : qsTr("Experimental driver: not yet checked on real hardware")
        color: driver !== null && !driver.available ? Theme.danger : Theme.warning
        Layout.leftMargin: 4
    }

    // Safety banner while any channel is forced
    Rectangle {
        visible: root.hil.forced_count > 0
        color: Theme.alpha(Theme.warning, 0.18)
        border.color: Theme.warning
        radius: Theme.smallRadius
        Layout.fillWidth: true
        implicitHeight: bannerRow.implicitHeight + 12
        RowLayout {
            id: bannerRow
            anchors.fill: parent
            anchors.margins: 6
            Label {
                text: qsTr("Forced channels: %1. Bindings and tests do not see their real values.").arg(root.hil.forced_count)
                color: Theme.warning
                font.bold: true
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
        }
    }

    RowLayout {
        visible: root.hil.is_open
        Layout.fillWidth: true
        Layout.leftMargin: 4
        Label {
            text: qsTr("Outputs only take values inside their range; a forced output ignores bindings until released.")
            color: Theme.muted
            Layout.fillWidth: true
            Layout.maximumWidth: Infinity
            elide: Text.ElideRight
        }
        Button {
            text: qsTr("All outputs safe")
            palette.button: Theme.danger
            palette.buttonText: "white"
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Release every forced channel and write every output's safe value")
            onClicked: root.report(root.hil.safe_state())
        }
    }

    Label {
        id: errorLabel
        color: Theme.danger
        visible: text.length > 0
        wrapMode: Text.Wrap
        Layout.fillWidth: true
        Layout.maximumWidth: Infinity
        Layout.leftMargin: 4
    }

    Label {
        visible: !root.hil.is_open
        text: qsTr("Open an I/O device for the bench. The simulated device has every channel kind, with its outputs wired back to its inputs.")
        color: Theme.muted
        wrapMode: Text.Wrap
        Layout.fillWidth: true
        Layout.maximumWidth: Infinity
        Layout.margins: 4
    }

    // Devices and their channels
    ListView {
        id: deviceList
        visible: root.hil.is_open
        clip: true
        spacing: 10
        Layout.fillWidth: true
        Layout.fillHeight: true
        ScrollBar.vertical: ScrollBar {}
        model: root.hil.devices
        delegate: ColumnLayout {
            id: deviceItem
            required property var modelData
            width: deviceList.width - 12
            spacing: 2

            RowLayout {
                Layout.fillWidth: true
                Label { text: deviceItem.modelData.alias; font.bold: true; font.pixelSize: 15 }
                Label {
                    text: [deviceItem.modelData.driver, deviceItem.modelData.model, deviceItem.modelData.device_id,
                           deviceItem.modelData.serial ? qsTr("serial %1").arg(deviceItem.modelData.serial) : ""]
                          .filter(part => part).join(" · ")
                    color: Theme.muted
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                    elide: Text.ElideRight
                }
                Label {
                    visible: deviceItem.modelData.error !== ""
                    text: deviceItem.modelData.error
                    color: Theme.danger
                    elide: Text.ElideRight
                    Layout.maximumWidth: 300
                }
                Button {
                    text: qsTr("Close")
                    flat: true
                    onClicked: root.hil.close_device(deviceItem.modelData.alias)
                }
            }

            Repeater {
                model: deviceItem.modelData.channels
                delegate: Rectangle {
                    id: channelItem
                    required property var modelData
                    Layout.fillWidth: true
                    implicitHeight: 38
                    radius: Theme.smallRadius
                    color: modelData.forced ? Theme.alpha(Theme.warning, 0.15) : Theme.alpha(Theme.card, 0.6)

                    RowLayout {
                        anchors.fill: parent
                        anchors.leftMargin: 10
                        anchors.rightMargin: 10
                        spacing: 10
                        Label {
                            text: channelItem.modelData.name
                            font.bold: true
                            Layout.preferredWidth: 110
                            elide: Text.ElideRight
                            ToolTip.visible: nameArea.containsMouse
                            ToolTip.text: channelItem.modelData.endpoint + (channelItem.modelData.description
                                          ? "\n" + channelItem.modelData.description : "")
                            MouseArea { id: nameArea; anchors.fill: parent; hoverEnabled: true }
                        }
                        Label {
                            text: channelItem.modelData.kind
                            color: Theme.muted
                            Layout.preferredWidth: 110
                        }
                        Label {
                            text: channelItem.modelData.text
                            font.family: "monospace"
                            Layout.preferredWidth: 110
                        }
                        Label {
                            text: channelItem.modelData.range
                            color: Theme.muted
                            Layout.preferredWidth: 110
                            elide: Text.ElideRight
                        }
                        Label {
                            text: channelItem.modelData.device_timing === "yes" ? qsTr("device timed") : ""
                            color: Theme.muted
                            Layout.preferredWidth: 90
                        }
                        Item { Layout.fillWidth: true }
                        Switch {
                            visible: channelItem.modelData.kind === "digital_out"
                            checked: channelItem.modelData.value === true
                            onToggled: root.report(root.hil.write_level(deviceItem.modelData.alias,
                                                                        channelItem.modelData.name, checked))
                        }
                        TextField {
                            id: valueField
                            visible: channelItem.modelData.output && channelItem.modelData.kind !== "digital_out"
                            placeholderText: channelItem.modelData.unit
                            Layout.preferredWidth: 90
                            onAccepted: root.report(root.hil.write(deviceItem.modelData.alias,
                                                                   channelItem.modelData.name, text))
                        }
                        TextField {
                            visible: channelItem.modelData.kind === "pwm_out"
                            placeholderText: qsTr("Hz")
                            text: channelItem.modelData.settings.frequency !== undefined
                                  ? String(channelItem.modelData.settings.frequency) : ""
                            Layout.preferredWidth: 80
                            ToolTip.visible: hovered
                            ToolTip.text: qsTr("PWM frequency")
                            onAccepted: root.report(root.hil.set_frequency(deviceItem.modelData.alias,
                                                                           channelItem.modelData.name,
                                                                           Number(text.replace(",", "."))))
                        }
                        TextField {
                            id: forceField
                            visible: !channelItem.modelData.forced
                            placeholderText: qsTr("force…")
                            Layout.preferredWidth: 80
                            ToolTip.visible: hovered
                            ToolTip.text: qsTr("Override: an output keeps this value, an input reports it to bindings and tests")
                            onAccepted: {
                                root.report(root.hil.force(deviceItem.modelData.alias, channelItem.modelData.name, text))
                                text = ""
                            }
                        }
                        Button {
                            visible: channelItem.modelData.forced
                            text: qsTr("Release")
                            onClicked: root.hil.release(deviceItem.modelData.alias, channelItem.modelData.name)
                        }
                    }
                }
            }
        }
    }

    RowLayout {
        visible: logList.count > 0
        Layout.fillWidth: true
        Label { text: qsTr("Log"); color: Theme.muted; leftPadding: 4 }
    }
    ListView {
        id: logList
        visible: count > 0
        clip: true
        Layout.fillWidth: true
        Layout.preferredHeight: 100
        Layout.fillHeight: !root.hil.is_open
        ScrollBar.vertical: ScrollBar {}
        model: root.hil.log
        onCountChanged: positionViewAtEnd()
        delegate: Label {
            required property var modelData
            width: logList.width - 10
            text: `${modelData.time} ${modelData.text}`
            font.family: "monospace"
            font.pixelSize: 12
            color: modelData.error ? Theme.danger : Theme.text
            elide: Text.ElideRight
        }
    }

    Item {
        visible: !root.hil.is_open && logList.count === 0
        Layout.fillHeight: true
    }
}
