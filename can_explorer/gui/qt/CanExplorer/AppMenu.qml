import QtQuick 2.15
import QtQuick.Controls 2.15
import CanExplorer 1.0

// All application actions; the window has no menu bar.
Menu {
    MenuItem { action: Actions.commandPalette }
    MenuSeparator {}
    MenuItem { action: Actions.newConnection }
    Menu {
        id: recentConnectionsMenu
        title: qsTr("Recent &Connections")
        icon.source: Actions.menuIcon("history")
        icon.width: 16  // Replaces the menu item's whole icon, so its size too
        icon.height: 16
        enabled: connectionManager.app_state.recent_connections.length > 0
        Instantiator {
            model: connectionManager.app_state.recent_connections
            delegate: MenuItem {
                required property var modelData
                required property int index
                text: modelData.label
                onTriggered: connectionManager.open_recent_connection(index)
            }
            onObjectAdded: (index, object) => recentConnectionsMenu.insertItem(index, object)
            onObjectRemoved: (index, object) => recentConnectionsMenu.removeItem(object)
        }
    }
    MenuItem { action: Actions.openLogFile }
    Menu {
        id: recentLogFilesMenu
        title: qsTr("Recent &Log Files")
        icon.source: Actions.menuIcon("history")
        icon.width: 16  // Replaces the menu item's whole icon, so its size too
        icon.height: 16
        enabled: connectionManager.app_state.recent_log_files.length > 0
        Instantiator {
            model: connectionManager.app_state.recent_log_files
            delegate: MenuItem {
                required property var modelData
                required property int index
                text: modelData.path
                onTriggered: connectionManager.open_recent_log_file(index)
            }
            onObjectAdded: (index, object) => recentLogFilesMenu.insertItem(index, object)
            onObjectRemoved: (index, object) => recentLogFilesMenu.removeItem(object)
        }
    }
    MenuItem { action: Actions.closeConnection }
    MenuSeparator {}
    MenuItem { action: Actions.openWorkspace }
    Menu {
        id: recentWorkspacesMenu
        title: qsTr("Recent W&orkspaces")
        icon.source: Actions.menuIcon("history")
        icon.width: 16  // Replaces the menu item's whole icon, so its size too
        icon.height: 16
        enabled: connectionManager.app_state.recent_workspaces.length > 0
        Instantiator {
            model: connectionManager.app_state.recent_workspaces
            delegate: MenuItem {
                required property var modelData
                required property int index
                text: modelData.name
                onTriggered: Actions.openRecentWorkspace(index)
            }
            onObjectAdded: (index, object) => recentWorkspacesMenu.insertItem(index, object)
            onObjectRemoved: (index, object) => recentWorkspacesMenu.removeItem(object)
        }
    }
    MenuItem { action: Actions.saveWorkspace }
    MenuItem { action: Actions.saveWorkspaceAs }
    MenuSeparator {}
    MenuItem { action: Actions.copy }
    MenuItem { action: Actions.selectAll }
    MenuSeparator {}
    MenuItem { action: Actions.editDatabase }
    MenuItem { action: Actions.convertDatabase }
    MenuItem { action: Actions.securityManager }
    MenuItem { action: Actions.plugins }
    MenuItem { action: Actions.preferences }
    MenuSeparator {}
    MenuItem { action: Actions.help }
    MenuItem { action: Actions.checkForUpdates }
    MenuItem { action: Actions.systemReport }
    MenuItem { action: Actions.about }
    MenuItem { action: Actions.exit }
}
