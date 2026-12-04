import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0

// Colour rules of the trace: rows matching a condition are tinted, the first matching rule decides.
Dialog {
    id: dialog
    readonly property var appState: connectionManager.app_state
    readonly property var palette: ["#2ecc71", "#e74c3c", "#f39c12", "#3498db", "#9b59b6", "#1abc9c", "#e91e63", "#95a5a6"]
    property var rules: []

    title: qsTr("Trace colour rules")
    modal: true
    anchors.centerIn: Overlay.overlay
    width: Math.min(560, Overlay.overlay.width - 48)
    standardButtons: Dialog.Save | Dialog.Cancel

    onAboutToShow: rules = appState.color_rules.map(rule => Object.assign({}, rule))
    onAccepted: appState.set_color_rules(rules.filter(rule => rule.condition.trim().length > 0))

    function update(index, changes) {
        const copy = rules.slice()
        copy[index] = Object.assign({}, copy[index], changes)
        rules = copy
    }

    function move(index, step) {
        const target = index + step
        if (target < 0 || target >= rules.length)
            return
        const copy = rules.slice()
        const item = copy.splice(index, 1)[0]
        copy.splice(target, 0, item)
        rules = copy
    }

    function add(condition, color) {
        rules = rules.concat([{ condition: condition, color: color, enabled: true, error: "" }])
    }

    ColumnLayout {
        spacing: 8
        width: dialog.availableWidth

        Label {
            text: qsTr("Conditions as in the trace search: identifiers (7E8, 100-1FF ext), data patterns (data=02 ?? 0D), "
                       + "byte tests (data[1] == 0x7F, data[0] & 0xF0 == 0x10) or signal comparisons "
                       + "(EngineData.EngineSpeed > 3000). The first enabled rule that matches colours the row.")
            wrapMode: Text.Wrap
            color: Theme.muted
            Layout.fillWidth: true
            Layout.maximumWidth: Infinity
        }

        Repeater {
            model: dialog.rules
            RowLayout {
                id: ruleRow
                required property var modelData
                required property int index
                spacing: 6
                Layout.fillWidth: true
                CheckBox {
                    checked: ruleRow.modelData.enabled
                    onToggled: dialog.update(ruleRow.index, { enabled: checked })
                }
                TextField {
                    text: ruleRow.modelData.condition
                    placeholderText: qsTr("Condition")
                    Layout.fillWidth: true
                    onEditingFinished: if (text !== ruleRow.modelData.condition)
                        dialog.update(ruleRow.index, { condition: text, error: "" })
                    color: ruleRow.modelData.error ? Theme.danger : Theme.text
                    ToolTip.visible: hovered && ruleRow.modelData.error.length > 0
                    ToolTip.text: ruleRow.modelData.error
                }
                // The rule's colour; a click opens the palette
                Rectangle {
                    id: colourButton
                    implicitWidth: 22
                    implicitHeight: 22
                    radius: 11
                    color: ruleRow.modelData.color
                    border.width: colourHover.hovered || palettePopup.visible ? 2 : 1
                    border.color: colourHover.hovered || palettePopup.visible ? Theme.text : Theme.border
                    HoverHandler { id: colourHover; cursorShape: Qt.PointingHandCursor }
                    TapHandler { onTapped: palettePopup.open() }
                    ToolTip.visible: colourHover.hovered && !palettePopup.visible
                    ToolTip.text: qsTr("Colour")
                    Popup {
                        id: palettePopup
                        y: colourButton.height + 4
                        x: colourButton.width - width
                        padding: 8
                        contentItem: Row {
                            spacing: 6
                            Repeater {
                                model: dialog.palette
                                Rectangle {
                                    id: swatch
                                    required property string modelData
                                    width: 20
                                    height: 20
                                    radius: 10
                                    color: modelData
                                    border.width: ruleRow.modelData.color === modelData ? 2 : 0
                                    border.color: Theme.text
                                    TapHandler {
                                        onTapped: {
                                            dialog.update(ruleRow.index, { color: swatch.modelData })
                                            palettePopup.close()
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                ChevronButton { direction: "up"; enabled: ruleRow.index > 0; onClicked: dialog.move(ruleRow.index, -1) }
                ChevronButton {
                    direction: "down"
                    enabled: ruleRow.index < dialog.rules.length - 1
                    onClicked: dialog.move(ruleRow.index, 1)
                }
                ToolButton {
                    text: "✕"
                    onClicked: dialog.rules = dialog.rules.filter((_, other) => other !== ruleRow.index)
                }
            }
        }

        Label {
            visible: dialog.rules.length === 0
            text: qsTr("No colour rules")
            color: Theme.muted
        }

        RowLayout {
            spacing: 8
            Button {
                text: qsTr("Add rule")
                onClicked: dialog.add("", dialog.palette[dialog.rules.length % dialog.palette.length])
            }
            Button {
                text: qsTr("UDS negative responses")
                ToolTip.visible: hovered
                ToolTip.text: qsTr("Single frames whose service byte is 0x7F (data[1] after the ISO-TP length byte)")
                onClicked: dialog.add("data[1] == 0x7F", "#e74c3c")
            }
            Button {
                text: qsTr("OBD responses")
                onClicked: dialog.add("7E8-7EF", "#2ecc71")
            }
        }
    }
}
