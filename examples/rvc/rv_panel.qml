// Example panel for rv_simulation.py: the water tanks, the lights, the thermostat and the house battery of the RV.
// The controls set the shared variables the nodes read ('pump', 'lights', 'setpoint'); everything shown is decoded
// from the RV-C frames on the bus. Several RV-C devices share one message and tell themselves apart by their
// instance, so the watches pass it: panel.signal("TANK_STATUS.relative_level", {instance: "fresh water"}).
import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15

Pane {
    id: root
    property var panel

    readonly property var pump: panel.variable("pump")
    readonly property var lights: panel.variable("lights")
    readonly property var setpoint: panel.variable("setpoint")

    readonly property var cabin: panel.signal("THERMOSTAT_AMBIENT_STATUS.ambient_temp", {instance: 1})
    readonly property var coolSetpoint: panel.signal("THERMOSTAT_STATUS_1.setpoint_temp_cool", {instance: 1})
    readonly property var fanSpeed: panel.signal("THERMOSTAT_STATUS_1.fan_speed", {instance: 1})
    readonly property var voltage: panel.signal("DC_SOURCE_STATUS_1.dc_voltage", {instance: "main house battery bank"})
    readonly property var current: panel.signal("DC_SOURCE_STATUS_1.dc_current", {instance: "main house battery bank"})

    function known(watch) { return watch.value !== undefined && watch.value !== null }
    function celsius(watch) { return known(watch) ? watch.number.toFixed(1) + " °C" : "–" }

    // A titled group of the panel
    component Section: ColumnLayout {
        property alias title: heading.text
        default property alias content: body.data
        spacing: 8
        Layout.fillWidth: true
        Layout.alignment: Qt.AlignTop
        Label { id: heading; font.bold: true; font.pixelSize: 15 }
        ColumnLayout { id: body; spacing: 8; Layout.fillWidth: true }
    }

    // One tank: its level as a bar, with litres and percent from its TANK_STATUS
    component Tank: ColumnLayout {
        id: tank
        property string instance
        property string title
        property color tint
        readonly property var level: root.panel.signal("TANK_STATUS.relative_level", {instance: instance})
        readonly property var litres: root.panel.signal("TANK_STATUS.absolute_level", {instance: instance})
        readonly property var size: root.panel.signal("TANK_STATUS.tank_size", {instance: instance})
        spacing: 2
        Layout.fillWidth: true
        RowLayout {
            Layout.fillWidth: true
            Label { text: tank.title; Layout.fillWidth: true }
            Label {
                text: root.known(tank.level)
                    ? qsTr("%1 / %2 L  (%3 %)").arg(tank.litres.number).arg(tank.size.number).arg(tank.level.number)
                    : "–"
                opacity: 0.8
            }
        }
        Rectangle {
            Layout.fillWidth: true
            implicitHeight: 14
            radius: 4
            color: Qt.rgba(0.5, 0.5, 0.5, 0.25)
            Rectangle {
                width: parent.width * Math.max(0, Math.min(1, tank.level.number / 100))
                height: parent.height
                radius: 4
                color: tank.tint
                Behavior on width { NumberAnimation { duration: 400; easing.type: Easing.OutCubic } }
            }
        }
    }

    // One dimmable light: a lamp that glows with the brightness its DC_DIMMER_STATUS_3 reports
    component Lamp: ColumnLayout {
        id: lamp
        property int instance
        readonly property var brightness: root.panel.signal(
            "DC_DIMMER_STATUS_3.operating_status_brightness", {instance: instance})
        spacing: 4
        Rectangle {
            Layout.alignment: Qt.AlignHCenter
            implicitWidth: 34
            implicitHeight: 34
            radius: 17
            color: Qt.rgba(1, 0.82, 0.35, 0.15 + 0.85 * Math.min(1, lamp.brightness.number / 100))
            border.color: Qt.rgba(1, 0.82, 0.35, 0.8)
            Behavior on color { ColorAnimation { duration: 300 } }
        }
        Label {
            Layout.alignment: Qt.AlignHCenter
            text: qsTr("Light %1").arg(lamp.instance)
            font.pixelSize: 11
        }
        Label {
            Layout.alignment: Qt.AlignHCenter
            text: root.known(lamp.brightness) ? lamp.brightness.number.toFixed(0) + " %" : "–"
            font.pixelSize: 11
            opacity: 0.8
        }
    }

    GridLayout {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        columns: 2
        columnSpacing: 32
        rowSpacing: 24

        Section {
            title: qsTr("Water")
            Tank { instance: "fresh water"; title: qsTr("Fresh water"); tint: "#5ec8f2" }
            Tank { instance: "gray waste"; title: qsTr("Grey water"); tint: "#9aa5b1" }
            Tank { instance: "black waste"; title: qsTr("Black water"); tint: "#8d6e63" }
            Switch {
                text: qsTr("Water pump (fresh → grey)")
                // Follows the variable, which nodes or the Variables list can change as well
                checked: root.pump.value === true
                onToggled: root.panel.set_variable("pump", checked)
            }
        }

        Section {
            title: qsTr("Lights")
            RowLayout {
                Label { text: qsTr("Brightness") }
                Slider {
                    id: lightSlider
                    from: 0
                    to: 100
                    stepSize: 5
                    value: root.lights.number
                    Layout.fillWidth: true
                    onMoved: root.panel.set_variable("lights", value)
                }
                Label { text: lightSlider.value.toFixed(0) + " %"; Layout.preferredWidth: 44 }
            }
            RowLayout {
                spacing: 24
                Layout.alignment: Qt.AlignHCenter
                Repeater {
                    model: [1, 2, 3]
                    Lamp { required property int modelData; instance: modelData }
                }
            }
        }

        Section {
            title: qsTr("Climate")
            RowLayout {
                Label { text: qsTr("Cooling setpoint") }
                Slider {
                    id: setpointSlider
                    from: 16
                    to: 30
                    stepSize: 0.5
                    value: root.known(root.setpoint) ? root.setpoint.number : 22
                    Layout.fillWidth: true
                    onMoved: root.panel.set_variable("setpoint", value)
                }
                Label { text: setpointSlider.value.toFixed(1) + " °C"; Layout.preferredWidth: 56 }
            }
            GridLayout {
                columns: 2
                columnSpacing: 16
                Label { text: qsTr("Cabin") }
                Label {
                    text: root.celsius(root.cabin)
                    font.pixelSize: 22
                    font.bold: true
                    color: root.known(root.cabin) && root.known(root.coolSetpoint)
                        && root.cabin.number > root.coolSetpoint.number + 0.5 ? "tomato" : palette.text
                }
                Label { text: qsTr("Thermostat setpoint") }
                Label { text: root.celsius(root.coolSetpoint) }
                Label { text: qsTr("Fan") }
                Label {
                    text: !root.known(root.fanSpeed) ? "–"
                        : root.fanSpeed.number > 0 ? qsTr("cooling, %1 %").arg(root.fanSpeed.number.toFixed(0))
                        : qsTr("off")
                }
            }
        }

        Section {
            title: qsTr("House battery")
            GridLayout {
                columns: 2
                columnSpacing: 16
                Label { text: qsTr("Voltage") }
                Label {
                    text: root.known(root.voltage) ? root.voltage.number.toFixed(2) + " V" : "–"
                    font.pixelSize: 22
                    font.bold: true
                }
                Label { text: qsTr("Current") }
                Label {
                    text: root.known(root.current)
                        ? qsTr("%1 A (%2)").arg(Math.abs(root.current.number).toFixed(1))
                            .arg(root.current.number < 0 ? qsTr("discharging") : qsTr("charging"))
                        : "–"
                }
            }
            Button {
                text: qsTr("Log the cabin temperature")
                onClicked: root.panel.log("Cabin " + root.celsius(root.cabin) + ", battery " + root.voltage.text)
            }
        }
    }
}
