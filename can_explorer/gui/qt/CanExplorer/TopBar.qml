import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import QtQuick.Window 2.15
import CanExplorer 1.0

// Breadcrumb, frame filter, connect button, notifications and the application menu.
Rectangle {
    id: root
    property var connection: null
    property string pageTitle: ""
    // Shown instead of the connection, e.g. "Database editor"
    property string title: ""
    property var notifications: []
    property bool sidebarCollapsed: false
    // Narrow: the page title (the sidebar shows it) and the update button's version give way to the buttons
    readonly property bool tight: width < 780

    signal clearNotifications()
    signal toggleSidebar()

    color: Theme.background
    implicitHeight: 72

    onConnectionChanged: filterField.text = connection ? connection.filter_text : ""

    // The filter set elsewhere (e.g. a click on a dashboard identifier) shows in the field
    Connections {
        target: root.connection
        ignoreUnknownSignals: true
        function onFilter_changed() {
            if (!filterField.activeFocus && root.connection)
                filterField.text = root.connection.filter_text
        }
    }

    // The window has no title bar: the top bar moves it, and a double click maximizes or restores it
    DragHandler {
        target: null
        grabPermissions: PointerHandler.CanTakeOverFromAnything
        onActiveChanged: if (active) root.Window.window.startSystemMove()
    }
    TapHandler {
        onDoubleTapped: root.toggleMaximized()
    }

    function toggleMaximized() {
        const window = root.Window.window
        if (window.visibility === Window.Maximized)
            window.showNormal()
        else
            window.showMaximized()
    }

    component WindowButton: ToolButton {
        id: windowButton
        property color hoverColor: Theme.alpha(Theme.text, 0.12)
        implicitWidth: 40
        implicitHeight: 32
        font.pixelSize: 15
        contentItem: Label {
            text: windowButton.text
            font: windowButton.font
            color: windowButton.hovered && windowButton.hoverColor === Theme.danger ? Theme.onDanger : Theme.text
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
        background: Rectangle {
            radius: Theme.smallRadius
            color: windowButton.hovered ? windowButton.hoverColor : "transparent"
        }
    }

    Rectangle {
        anchors.bottom: parent.bottom
        width: parent.width
        height: 1
        color: Theme.alpha(Theme.border, 0.6)
    }

    RowLayout {
        anchors.fill: parent
        anchors.leftMargin: 16
        anchors.rightMargin: 20
        spacing: root.tight ? 4 : 8

        // Collapse or reveal the sidebar (also Ctrl+\): ⇤ pushes it shut, ⇥ reveals it
        WindowButton {
            text: root.sidebarCollapsed ? "▢" : "◧"
            hoverColor: Theme.alpha(Theme.text, 0.12)
            onClicked: root.toggleSidebar()
            ToolTip.visible: hovered
            ToolTip.delay: 600
            ToolTip.text: root.sidebarCollapsed ? qsTr("Show sidebar (Ctrl+\\)") : qsTr("Hide sidebar (Ctrl+\\)")
        }

        // The breadcrumb and the filter shrink (eliding) when the window is narrow
        Label {
            text: root.title || (root.connection ? root.connection.name : qsTr("Welcome"))
            color: Theme.text
            font.pixelSize: 16
            elide: Text.ElideRight
            Layout.fillWidth: true
            Layout.minimumWidth: Math.min(implicitWidth, 60)
            Layout.maximumWidth: Math.ceil(implicitWidth)
        }
        Label {
            visible: (root.connection !== null || root.pageTitle.length > 0) && !root.tight
            text: "/"
            color: Theme.muted
            font.pixelSize: 16
        }
        Label {
            visible: (root.connection !== null || root.pageTitle.length > 0) && !root.tight
            text: root.pageTitle
            color: Theme.muted
            font.pixelSize: 16
            elide: Text.ElideRight
            Layout.fillWidth: true
            Layout.minimumWidth: Math.min(implicitWidth, 60)
            Layout.maximumWidth: Math.ceil(implicitWidth)
        }

        Item { Layout.fillWidth: true }

        TextField {
            id: filterField
            visible: root.connection !== null
            placeholderText: qsTr("Filter: 100-1FF !123 ext rx fd")
            Layout.preferredWidth: 300
            Layout.minimumWidth: 90
            Layout.maximumWidth: 300
            Layout.fillWidth: true
            Layout.preferredHeight: 40
            leftPadding: 18
            color: root.connection && root.connection.filter_error ? Theme.danger : Theme.text
            placeholderTextColor: Theme.muted
            onTextEdited: root.connection.set_filter(text)
            ToolTip.visible: hovered && root.connection !== null && root.connection.filter_error.length > 0
            ToolTip.text: root.connection ? root.connection.filter_error : ""
            background: Rectangle {
                radius: height / 2
                color: Theme.card
                border.color: filterField.activeFocus ? Theme.accent : Theme.alpha(Theme.border, 0.8)
            }
        }

        Button {
            id: connectButton
            visible: root.connection !== null
            text: !root.connection ? "" : root.connection.connected
                ? (root.connection.is_replay ? qsTr("Stop") : qsTr("Disconnect"))
                : (root.connection.is_replay ? qsTr("Replay") : qsTr("Connect"))
            Layout.preferredHeight: 40
            onClicked: root.connection.connected ? root.connection.close() : root.connection.open()
            highlighted: root.connection !== null && !root.connection.connected
            font.bold: true
            Layout.preferredWidth: Math.max(root.tight ? 0 : 120, implicitWidth)
            Layout.minimumWidth: implicitWidth  // Its text says what a click does: never shortened
        }

        // A new release, found by the automatic check
        Button {
            visible: connectionManager.updates.state === "available"
            // Compact, as the top bar is already full with a connection open; just the arrow when narrow
            text: root.tight ? "⬆" : "⬆ " + connectionManager.updates.version
            horizontalPadding: root.tight ? 0 : 14
            Layout.preferredWidth: root.tight ? 40 : -1  // The style's pill is at least 80 wide
            Layout.minimumWidth: root.tight ? 40 : implicitWidth
            highlighted: true
            ToolTip.visible: hovered
            ToolTip.text: qsTr("CANExplorer %1 is available").arg(connectionManager.updates.version)
            onClicked: Actions.checkForUpdates.trigger()
        }

        // Help for the current view
        ToolButton {
            text: "?"
            font.pixelSize: 18
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Help for this view (F1)")
            onClicked: Actions.help.trigger()
        }

        // Notifications
        ToolButton {
            id: bell
            text: "🔔"
            font.pixelSize: 18
            ToolTip.visible: hovered
            ToolTip.text: qsTr("Notifications")
            onClicked: notificationPopup.open()

            Rectangle {
                visible: root.notifications.length > 0
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.margins: 2
                width: Math.max(18, badge.implicitWidth + 8)
                height: 18
                radius: 9
                color: Theme.danger
                Label {
                    id: badge
                    anchors.centerIn: parent
                    text: root.notifications.length > 99 ? "99+" : root.notifications.length
                    color: Theme.onDanger
                    font.pixelSize: 11
                    font.bold: true
                }
            }

            Popup {
                id: notificationPopup
                y: bell.height + 6
                x: bell.width - width
                width: 420
                padding: 12
                background: GlassPanel {}
                contentItem: ColumnLayout {
                    spacing: 8
                    RowLayout {
                        Label {
                            text: qsTr("Notifications")
                            color: Theme.text
                            font.bold: true
                            Layout.fillWidth: true
                            Layout.maximumWidth: Infinity
                        }
                        Button {
                            text: qsTr("Clear")
                            flat: true
                            enabled: root.notifications.length > 0
                            onClicked: root.clearNotifications()
                        }
                    }
                    Label {
                        visible: root.notifications.length === 0
                        text: qsTr("No notifications")
                        color: Theme.muted
                    }
                    ListView {
                        clip: true
                        spacing: 6
                        model: root.notifications.slice().reverse()
                        Layout.fillWidth: true
                        Layout.preferredHeight: Math.min(contentHeight, 360)
                        delegate: Rectangle {
                            required property var modelData
                            width: ListView.view.width
                            height: message.implicitHeight + 16
                            radius: Theme.smallRadius
                            color: Theme.cardAlt
                            Label {
                                id: message
                                anchors.fill: parent
                                anchors.margins: 8
                                text: `${modelData.time}  ${modelData.text}`
                                color: Theme.text
                                wrapMode: Text.Wrap
                            }
                        }
                    }
                }
            }
        }

        // Application menu
        ToolButton {
            id: menuButton
            text: "⋮"
            font.pixelSize: 20
            onClicked: appMenu.popup(menuButton, 0, menuButton.height)
            AppMenu { id: appMenu }
        }

        Rectangle {
            width: 1
            height: 28
            color: Theme.alpha(Theme.border, 0.8)
        }

        // Window controls
        RowLayout {
            spacing: 2
            WindowButton {
                text: "—"
                ToolTip.visible: hovered
                ToolTip.text: qsTr("Minimize")
                onClicked: root.Window.window.showMinimized()
            }
            WindowButton {
                text: root.Window.window && root.Window.window.visibility === Window.Maximized ? "❐" : "☐"
                ToolTip.visible: hovered
                ToolTip.text: text === "❐" ? qsTr("Restore") : qsTr("Maximize")
                onClicked: root.toggleMaximized()
            }
            WindowButton {
                text: "✕"
                hoverColor: Theme.danger
                ToolTip.visible: hovered
                ToolTip.text: qsTr("Close")
                onClicked: Actions.exit.trigger()
            }
        }
    }
}
