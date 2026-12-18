import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0

// Plugins (can_explorer/core/app/plugins.py): what is installed, who built it, what it adds; enable or disable each.
Dialog {
    id: dialog
    readonly property var controller: pluginsController

    title: qsTr("Plugins")
    modal: true
    anchors.centerIn: Overlay.overlay
    standardButtons: Dialog.Close
    width: Math.min(820, Overlay.overlay ? Overlay.overlay.width - 48 : 820)
    height: Math.min(680, Overlay.overlay ? Overlay.overlay.height - 48 : 680)

    function stateColor(state) {
        switch (state) {
        case "loaded": return Theme.success
        case "broken": return Theme.danger
        case "refused": return Theme.warning
        default: return Theme.muted
        }
    }

    function signatureText(plugin) {
        switch (plugin.signature) {
        case "signed": return qsTr("Signed by %1").arg(plugin.signature_detail)
        case "unsigned": return qsTr("Unsigned")
        case "invalid": return qsTr("Invalid signature: %1").arg(plugin.signature_detail)
        case "untrusted": return qsTr("Untrusted signer")
        default: return qsTr("Signature not checked")
        }
    }

    function kindName(kind) {
        switch (kind) {
        case "decoder": return qsTr("Protocol decoder")
        case "mcp_tool": return qsTr("MCP tool")
        case "log_format": return qsTr("Log format")
        case "database_format": return qsTr("Database format")
        case "listener": return qsTr("Receive listener")
        case "view": return qsTr("View")
        case "action": return qsTr("Command")
        case "security_addon": return qsTr("Security add-on")
        default: return kind
        }
    }

    FileChooser {
        id: wheelChooser
        title: qsTr("Install a plugin wheel")
        nameFilters: [qsTr("Python wheels (*.whl)")]
        onAccepted: messageLabel.text = dialog.controller.install_wheel(selectedFile)
    }

    ColumnLayout {
        anchors.fill: parent
        spacing: 10

        Label {
            text: qsTr("Plugins add protocol decoders, file formats, MCP tools, views and more. A plugin runs inside CANExplorer with your permissions: enable only plugins you trust. A newly found plugin stays disabled until you enable it.")
            color: Theme.muted
            wrapMode: Text.Wrap
            Layout.fillWidth: true
            Layout.maximumWidth: Infinity
        }

        RowLayout {
            spacing: 8
            Layout.fillWidth: true

            CheckBox {
                text: qsTr("Signed plugins only")
                checked: dialog.controller.require_signature
                onToggled: dialog.controller.set_require_signature(checked)
                ToolTip.visible: hovered
                ToolTip.text: qsTr("Refuse plugins not signed by a trusted package signer (Security Manager → Add → Add-on signer). Applies to plugins loaded from now on.")
            }
            Item { Layout.fillWidth: true }
            Button {
                text: qsTr("Install from wheel…")
                onClicked: wheelChooser.open()
            }
            Button {
                text: qsTr("Open plugin folder")
                onClicked: dialog.controller.open_plugin_folder()
            }
        }

        Label {
            id: messageLabel
            visible: text.length > 0
            color: Theme.warning
            wrapMode: Text.Wrap
            Layout.fillWidth: true
            Layout.maximumWidth: Infinity
        }

        Label {
            visible: list.count === 0
            text: qsTr("No plugins installed. Install a plugin package (pip or uv) into CANExplorer's environment, install a wheel, or put a plugin.py into a folder of %1.").arg(dialog.controller.plugin_folder)
            color: Theme.muted
            wrapMode: Text.Wrap
            Layout.fillWidth: true
            Layout.maximumWidth: Infinity
        }

        ListView {
            id: list
            clip: true
            spacing: 8
            model: dialog.controller.plugins
            Layout.fillWidth: true
            Layout.fillHeight: true
            ScrollBar.vertical: ScrollBar {}

            delegate: Card {
                id: card
                required property var modelData
                width: list.width - 12
                height: body.implicitHeight + 2 * padding
                padding: 14

                ColumnLayout {
                    id: body
                    anchors.fill: parent
                    spacing: 6

                    RowLayout {
                        spacing: 8
                        Layout.fillWidth: true

                        Label {
                            text: card.modelData.title + (card.modelData.version ? "  " + card.modelData.version : "")
                            color: Theme.text
                            font.bold: true
                            elide: Text.ElideRight
                            Layout.fillWidth: true
                        }
                        Pill {
                            text: card.modelData.state
                            tint: dialog.stateColor(card.modelData.state)
                        }
                        Switch {
                            checked: card.modelData.enabled
                            ToolTip.visible: hovered
                            ToolTip.text: checked ? qsTr("Disable: its contributions are withdrawn at once") : qsTr("Enable: loads it now")
                            onToggled: {
                                const error = dialog.controller.set_enabled(card.modelData.name, checked)
                                messageLabel.text = error ? qsTr("%1 did not load: %2").arg(card.modelData.name).arg(error) : ""
                            }
                        }
                    }

                    Label {
                        visible: text.length > 0
                        text: card.modelData.description
                        color: Theme.text
                        wrapMode: Text.Wrap
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                    }

                    Label {
                        text: qsTr("%1 · %2 · API %3").arg(card.modelData.origin || card.modelData.source)
                            .arg(dialog.signatureText(card.modelData)).arg(card.modelData.api_version || "?")
                        color: card.modelData.signature === "invalid" ? Theme.danger : Theme.muted
                        font.pixelSize: 12
                        wrapMode: Text.Wrap
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                    }

                    Label {
                        visible: card.modelData.reason.length > 0
                        text: card.modelData.reason
                        color: dialog.stateColor(card.modelData.state)
                        font.pixelSize: 12
                        wrapMode: Text.Wrap
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                    }

                    Label {
                        visible: card.modelData.contributions.length > 0
                        text: qsTr("Adds: %1").arg(card.modelData.contributions.map(
                            c => dialog.kindName(c.kind) + " " + (c.detail && c.kind !== "listener" ? c.detail : c.name)
                                + (c.kind === "listener" ? " (" + c.detail + ")" : "")).join(", "))
                        color: Theme.text
                        font.pixelSize: 12
                        wrapMode: Text.Wrap
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                    }

                    Label {
                        visible: card.modelData.unfiltered_listeners > 0
                        text: qsTr("Receives every frame: this plugin may slow down busy buses.")
                        color: Theme.warning
                        font.pixelSize: 12
                        Layout.fillWidth: true
                    }

                    Repeater {
                        model: card.modelData.notes.concat(card.modelData.errors)
                        Label {
                            required property var modelData
                            required property int index
                            text: (index < card.modelData.notes.length ? "ⓘ " : "⚠ ") + modelData
                            color: index < card.modelData.notes.length ? Theme.muted : Theme.danger
                            font.pixelSize: 12
                            wrapMode: Text.Wrap
                            Layout.fillWidth: true
                            Layout.maximumWidth: Infinity
                        }
                    }

                    CheckBox {
                        visible: card.modelData.contributions.some(c => c.kind === "mcp_tool")
                        text: qsTr("Expose to MCP (its tools are offered to AI agents from the next server start)")
                        checked: card.modelData.expose_mcp
                        onToggled: dialog.controller.set_expose_mcp(card.modelData.name, checked)
                    }

                    CheckBox {
                        visible: card.modelData.allow_diagnostics || card.modelData.state === "loaded"
                        text: qsTr("Allow diagnostic requests (on the selected connection, without asking)")
                        checked: card.modelData.allow_diagnostics
                        onToggled: dialog.controller.set_allow_diagnostics(card.modelData.name, checked)
                    }
                }
            }
        }

        Label {
            text: qsTr("Plugin API %1 · Writing a plugin: see the Help (F1) → Plugins").arg(dialog.controller.api_version)
            color: Theme.muted
            font.pixelSize: 11
            Layout.alignment: Qt.AlignRight
        }
    }
}
