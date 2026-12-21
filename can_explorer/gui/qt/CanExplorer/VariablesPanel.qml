import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0


// The variables of a simulation: declared ones (type, unit, range, access) grouped by namespace, and the undeclared
// ones scripts set. Values are set here, variables declared, imported (.json, CANoe .vsysvar), exported and plotted;
// the bindings dialog connects them to signals and I/O channels.
ColumnLayout {
    id: root
    required property var simulation
    signal report(string error)

    spacing: 4

    RowLayout {
        Layout.leftMargin: 4
        Layout.rightMargin: 4
        Label { text: qsTr("Variables"); font.bold: true }
        Item { Layout.fillWidth: true }
        ToolButton {
            text: qsTr("Declare…")
            onClicked: declarationDialog.edit(null)
        }
        ToolButton {
            text: qsTr("Bindings…")
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Connect variables to signals and I/O channels")
            onClicked: bindingsDialog.open()
        }
        ToolButton {
            text: "⋯"
            onClicked: moreMenu.popup()
            Menu {
                id: moreMenu
                MenuItem { text: qsTr("Import declarations…"); onTriggered: importDialog.open() }
                MenuItem { text: qsTr("Export declarations…"); onTriggered: exportDialog.open() }
            }
        }
    }
    RowLayout {
        Layout.leftMargin: 4
        Layout.rightMargin: 4
        TextField { id: variableName; placeholderText: qsTr("name"); Layout.preferredWidth: 110 }
        TextField {
            id: variableValue
            placeholderText: qsTr("value")
            Layout.fillWidth: true
            onAccepted: root.report(root.simulation.set_variable(variableName.text, text))
        }
        Button {
            text: qsTr("Set")
            onClicked: root.report(root.simulation.set_variable(variableName.text, variableValue.text))
        }
    }
    Label {
        visible: root.simulation.bindings.length > 0
        text: qsTr("Bindings: %1").arg(root.simulation.bindings.length)
              + (root.simulation.binding_problems.length
                 ? " · " + qsTr("problems: %1").arg(root.simulation.binding_problems.length) : "")
        color: root.simulation.binding_problems.length ? Theme.warning : Theme.muted
        leftPadding: 4
        MouseArea { anchors.fill: parent; onClicked: bindingsDialog.open() }
    }
    ListView {
        id: variableList
        clip: true
        Layout.fillWidth: true
        Layout.fillHeight: true
        ScrollBar.vertical: ScrollBar {}
        model: root.simulation.variable_rows  // A list model (gui/simulation.py)
        section.property: "namespace"
        section.delegate: Label {
            required property string section
            text: section || qsTr("(no namespace)")
            color: Theme.muted
            font.bold: true
            topPadding: 6
            leftPadding: 4
        }
        delegate: ItemDelegate {
            id: variableItem
            required property var modelData
            width: variableList.width
            onClicked: {
                variableName.text = modelData.name
                variableValue.text = modelData.declared && modelData.type === "enum" ? "" : modelData.value
            }
            contentItem: RowLayout {
                spacing: 6
                Label {
                    text: variableItem.modelData.short_name
                    font.family: "monospace"
                    color: variableItem.modelData.declared ? Theme.text : Theme.muted
                    Layout.preferredWidth: 120
                    elide: Text.ElideRight
                    ToolTip.visible: variableItem.hovered && (variableItem.modelData.description || !variableItem.modelData.declared)
                    ToolTip.text: variableItem.modelData.declared ? variableItem.modelData.description
                                                                   : qsTr("Not declared: any value is accepted")
                }
                Label {
                    text: variableItem.modelData.value
                    font.family: "monospace"
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                    elide: Text.ElideRight
                }
                Label {
                    visible: variableItem.modelData.declared
                    text: variableItem.modelData.type + (variableItem.modelData.range ? " " + variableItem.modelData.range : "")
                    color: Theme.muted
                    font.pixelSize: 11
                    elide: Text.ElideRight
                    Layout.maximumWidth: 120
                }
                Label {
                    visible: variableItem.modelData.read_only
                    text: "🔒"
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Read-only: set by bindings, nodes and tests, not by panels")
                }
                CheckBox {
                    visible: variableItem.modelData.numeric
                    checked: variableItem.modelData.plotted
                    padding: 0
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Plot as var:%1").arg(variableItem.modelData.name)
                    onToggled: root.simulation.plot_variable(variableItem.modelData.name, checked)
                }
                ToolButton {
                    text: "✎"
                    padding: 2
                    ToolTip.visible: hovered
                    ToolTip.text: variableItem.modelData.declared ? qsTr("Edit the declaration") : qsTr("Declare")
                    onClicked: declarationDialog.edit(variableItem.modelData)
                }
            }
        }
    }

    Dialog {
        id: declarationDialog
        objectName: "declarationDialog"
        property string previousName: ""
        title: previousName ? qsTr("Variable %1").arg(previousName) : qsTr("Declare a variable")
        modal: true
        anchors.centerIn: Overlay.overlay

        function edit(entry) {
            const declaration = entry && entry.declared ? entry.declaration : {}
            previousName = entry && entry.declared ? entry.name : ""
            nameField.text = entry ? entry.name : ""
            typeBox.currentIndex = Math.max(0, root.simulation.variable_types.indexOf(declaration.type || "float"))
            unitField.text = declaration.unit || ""
            minimumField.text = declaration.minimum !== undefined ? String(declaration.minimum) : ""
            maximumField.text = declaration.maximum !== undefined ? String(declaration.maximum) : ""
            initialField.text = declaration.initial !== undefined ? String(declaration.initial) : ""
            valuesField.text = declaration.values
                ? Object.keys(declaration.values).map(key => `${key}=${declaration.values[key]}`).join(", ") : ""
            lengthField.text = declaration.length ? String(declaration.length) : ""
            elementBox.currentIndex = declaration.element === "int" ? 1 : 0
            descriptionField.text = declaration.description || ""
            readOnlyBox.checked = !!declaration.read_only
            dialogError.text = ""
            open()
        }

        onAccepted: {
            const error = root.simulation.declare_variable({
                previous_name: previousName, name: nameField.text, type: typeBox.currentText, unit: unitField.text,
                minimum: minimumField.text, maximum: maximumField.text, initial: initialField.text,
                values: typeBox.currentText === "enum" ? valuesField.text : "",
                length: typeBox.currentText === "array" && lengthField.text ? Number(lengthField.text) : 0,
                element: elementBox.currentText, description: descriptionField.text, read_only: readOnlyBox.checked
            })
            if (error) {
                dialogError.text = error
                open()
            }
        }

        GridLayout {
            columns: 2
            Label { text: qsTr("Name") }
            TextField {
                id: nameField
                placeholderText: qsTr("Namespace::Name")
                Layout.preferredWidth: 260
            }
            Label { text: qsTr("Type") }
            ComboBox { id: typeBox; model: root.simulation.variable_types }
            Label { text: qsTr("Unit") }
            TextField { id: unitField }
            Label { text: qsTr("Minimum") }
            TextField { id: minimumField; placeholderText: qsTr("none") }
            Label { text: qsTr("Maximum") }
            TextField { id: maximumField; placeholderText: qsTr("none") }
            Label { text: qsTr("Initial value") }
            TextField { id: initialField; placeholderText: qsTr("default") }
            Label { text: qsTr("Value names"); visible: typeBox.currentText === "enum" }
            TextField {
                id: valuesField
                visible: typeBox.currentText === "enum"
                placeholderText: "0=Off, 1=On"
            }
            Label { text: qsTr("Length"); visible: typeBox.currentText === "array" }
            TextField {
                id: lengthField
                visible: typeBox.currentText === "array"
                placeholderText: qsTr("any")
                validator: IntValidator { bottom: 0 }
            }
            Label { text: qsTr("Elements"); visible: typeBox.currentText === "array" }
            ComboBox { id: elementBox; visible: typeBox.currentText === "array"; model: ["float", "int"] }
            Label { text: qsTr("Description") }
            TextField { id: descriptionField; Layout.fillWidth: true }
            Item { width: 1 }
            CheckBox {
                id: readOnlyBox
                text: qsTr("Read-only for panels and the GUI (a measured value)")
            }
            Item { width: 1 }
            Label {
                id: dialogError
                visible: text.length > 0
                color: Theme.danger
                wrapMode: Text.Wrap
                Layout.preferredWidth: 260
            }
        }

        footer: DialogButtonBox {
            Button {
                visible: declarationDialog.previousName !== ""
                text: qsTr("Remove declaration")
                DialogButtonBox.buttonRole: DialogButtonBox.DestructiveRole
                onClicked: {
                    root.simulation.remove_declaration(declarationDialog.previousName)
                    declarationDialog.close()
                }
            }
            Button { text: qsTr("OK"); DialogButtonBox.buttonRole: DialogButtonBox.AcceptRole }
            Button { text: qsTr("Cancel"); DialogButtonBox.buttonRole: DialogButtonBox.RejectRole }
        }
    }

    BindingsDialog {
        id: bindingsDialog
        objectName: "bindingsDialog"
        simulation: root.simulation
    }

    FileChooser {
        id: importDialog
        title: qsTr("Import variable declarations")
        fileMode: FileChooser.OpenFile
        nameFilters: [qsTr("Variable declarations (*.json *.vsysvar)")]
        onAccepted: root.report(root.simulation.import_declarations(selectedFile))
    }

    FileChooser {
        id: exportDialog
        title: qsTr("Export variable declarations")
        fileMode: FileChooser.SaveFile
        nameFilters: [qsTr("Variable declarations (*.json)")]
        onAccepted: root.report(root.simulation.export_declarations(selectedFile))
    }
}
