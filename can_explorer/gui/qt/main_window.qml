import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import QtQuick.Window 2.15
import CanExplorer 1.0


ApplicationWindow {
    visible: true
    flags: Qt.Window | Qt.FramelessWindowHint
    width: 1200
    height: 750
    id: mainWindow
    title: connectionManager.workspace_name ? `${connectionManager.workspace_name} — ${metadata.name}` : metadata.name

    readonly property int currentIndex: Math.min(selectedIndex, connectionManager.connections.length - 1)
    property int selectedIndex: -1
    readonly property var currentConnection: currentIndex >= 0 ? connectionManager.connections[currentIndex] : null
    // Depends on connectionViews.count so it re-evaluates when a connection is added or removed, not only when the
    // index changes: itemAt() is a plain call, so otherwise removing a connection leaves this pointing at the
    // destroyed delegate and the sidebar's view list disappears.
    readonly property var currentConnectionView:
        currentIndex >= 0 && currentIndex < connectionViews.count ? connectionViews.itemAt(currentIndex) : null
    property var notifications: []
    // A tool shown instead of the connections: "", "database-editor", "multi-bus", "compare", "ethercat", "physical-io", "hil-io",
    // "doip", "someip", "ethernet", "flexray", "gateway", "setup", or "plugin:<key>" for a view a plugin adds
    property string tool: ""
    property bool closeConfirmed: false
    property int connectionCount: 0  // Tracks additions, to leave the welcome page when a connection is added
    // Dragged with the handle on the right edge of the sidebar
    property int sidebarWidth: Theme.sidebarWidth
    readonly property int maximumSidebarWidth: Math.min(connectionManager.app_state.max_sidebar_width, width / 2)
    // Hidden entirely when collapsed (toggled from the top bar or Ctrl+\); the state is remembered
    property bool sidebarCollapsed: false
    // Icon-only rail width: wide enough for the 38px avatar plus the delegates' 12px horizontal padding each side
    readonly property int collapsedSidebarWidth: 64
    // True only while a collapse/reveal is animating, so the width animation does not also affect drag-resizing
    property bool sidebarAnimating: false

    function toggleSidebar() {
        sidebarAnimating = true
        sidebarCollapsed = !sidebarCollapsed
        connectionManager.app_state.set_sidebar_collapsed(sidebarCollapsed)
    }

    function currentView() {
        return tool === "" ? currentConnectionView : tool === "multi-bus" ? multiBusView : null
    }

    // Switch to the next (delta = +1) or previous (delta = -1) open connection, wrapping around, and leave any tool
    // so the connection's view is shown. Used by the Ctrl+Tab / Ctrl+PageDown shortcuts.
    function switchConnection(delta) {
        const count = connectionManager.connections.length
        if (count === 0)
            return
        const next = currentIndex < 0 ? (delta > 0 ? 0 : count - 1)
                                      : (currentIndex + delta + count) % count
        mainWindow.selectedIndex = next
        mainWindow.tool = ""
    }

    // The help page that matches what is on screen (a tool, or the current connection view's page)
    function currentHelpKey() {
        return tool !== "" ? tool : (currentConnectionView ? currentConnectionView.page : "")
    }

    // Everything the command palette offers, for the current state of the window
    function paletteCommands() {
        const commands = []
        const add = (category, title, run, shortcut, enabled) =>
            commands.push({ category: category, title: title, run: run, shortcut: shortcut || "", enabled: enabled !== false })
        const label = action => action.text.replace("&", "").replace("...", "…")
        const actions = [
            [Actions.newConnection, "Ctrl+N"], [Actions.openLogFile, "Ctrl+O"], [Actions.closeConnection, "Ctrl+W"],
            [Actions.openWorkspace, "Ctrl+Shift+O"], [Actions.saveWorkspace, "Ctrl+S"],
            [Actions.saveWorkspaceAs, "Ctrl+Shift+S"], [Actions.editDatabase, ""], [Actions.convertDatabase, ""],
            [Actions.copy, "Ctrl+C"], [Actions.selectAll, "Ctrl+A"], [Actions.securityManager, ""], [Actions.plugins, ""],
            [Actions.preferences, ""],
            [Actions.help, "F1"], [Actions.checkForUpdates, ""], [Actions.systemReport, ""], [Actions.about, ""], [Actions.exit, "Ctrl+Q"],
        ]
        for (const [action, shortcut] of actions)
            add(qsTr("Command"), label(action), () => action.trigger(), shortcut, action.enabled)
        add(qsTr("Command"), mainWindow.sidebarCollapsed ? qsTr("Reveal the sidebar") : qsTr("Collapse the sidebar"),
            () => mainWindow.toggleSidebar(), "Ctrl+\\")
        if (connectionManager.connections.length > 1) {
            add(qsTr("Connection"), qsTr("Next connection"), () => mainWindow.switchConnection(1), "Ctrl+Tab")
            add(qsTr("Connection"), qsTr("Previous connection"), () => mainWindow.switchConnection(-1), "Ctrl+Shift+Tab")
        }
        const connection = mainWindow.currentConnection
        const view = mainWindow.currentConnectionView
        if (connection && view) {
            for (const page of view.pages)
                add(qsTr("View"), page.title, () => { view.page = page.key; mainWindow.tool = "" })
            add(qsTr("Connection"), connection.connected ? qsTr("Disconnect %1").arg(connection.name)
                                                        : qsTr("Connect %1").arg(connection.name),
                () => connection.connected ? connection.close() : connection.open())
            add(qsTr("Connection"), connection.paused ? qsTr("Resume the trace") : qsTr("Pause the trace"),
                () => connection.set_paused(!connection.paused))
            add(qsTr("Connection"), qsTr("Clear the trace and statistics"), () => connection.clear())
        }
        connectionManager.connections.forEach((item, index) =>
            add(qsTr("Go to"), qsTr("Connection %1").arg(item.name), () => { mainWindow.selectedIndex = index; mainWindow.tool = "" }))
        for (const [key, title] of [["database-editor", qsTr("Database editor")], ["multi-bus", qsTr("Multi-bus trace")],
                                    ["compare", qsTr("Compare recordings")], ["ethercat", qsTr("EtherCAT (CoE)")],
                                    ["physical-io", qsTr("Physical I/O")], ["hil-io", qsTr("HIL I/O")],
                                    ["doip", qsTr("DoIP")],
                                    ["someip", qsTr("SOME/IP")], ["ethernet", qsTr("Ethernet capture")],
                                    ["flexray", qsTr("FlexRay")],
                                    ["gateway", qsTr("Bus gateway")], ["setup", qsTr("Measurement setup")]])
            add(qsTr("Tool"), title, () => mainWindow.tool = key)
        for (const view of pluginsController.views)
            add(qsTr("Tool"), view.title, () => mainWindow.tool = "plugin:" + view.key)
        for (const action of pluginsController.actions)
            add(qsTr("Plugin"), action.title, () => mainWindow.runPluginAction(action.key), action.shortcut)
        for (const theme of connectionManager.app_state.themes)
            add(qsTr("Theme"), theme, () => connectionManager.app_state.set_theme(theme))
        for (const language of connectionManager.app_state.languages)
            add(qsTr("Language"), language.name, () => connectionManager.app_state.set_language(language.code))
        return commands
    }

    // A command a plugin adds (PluginContext.add_action); its errors are shown, and recorded on the plugin
    function runPluginAction(key) {
        const error = pluginsController.trigger_action(key)
        if (error)
            mainWindow.notify(error)
    }

    // The title of a plugin view's tool page ("plugin:<key>"), or ""
    function pluginViewTitle(tool) {
        if (!tool.startsWith("plugin:"))
            return ""
        const view = pluginsController.views.find(item => "plugin:" + item.key === tool)
        return view ? view.title : ""
    }

    function notify(text) {
        notifications = notifications.concat([{ time: new Date().toLocaleTimeString(Qt.locale(), "HH:mm:ss"), text: text }])
        toast.show(text)
    }

    Binding {
        target: Theme
        property: "name"
        value: connectionManager.app_state.theme
    }
    Binding {
        target: Theme
        property: "systemLightName"
        value: connectionManager.app_state.system_light_theme
    }
    Binding {
        target: Theme
        property: "systemDarkName"
        value: connectionManager.app_state.system_dark_theme
    }

    color: Theme.background
    palette.window: Theme.background
    palette.windowText: Theme.text
    palette.base: Theme.cardAlt
    palette.alternateBase: Theme.card
    palette.text: Theme.text
    palette.button: Theme.card
    palette.buttonText: Theme.text
    palette.highlight: Theme.accent
    palette.highlightedText: Theme.onAccent
    palette.light: Qt.lighter(Theme.card, 1.3)
    palette.midlight: Qt.lighter(Theme.card, 1.15)
    palette.mid: Theme.border
    palette.dark: Theme.cardAlt
    palette.shadow: "black"
    palette.toolTipBase: Theme.card
    palette.toolTipText: Theme.text
    palette.placeholderText: Theme.muted
    palette.brightText: "white"
    palette.link: Theme.accent

    Component.onCompleted: {
        pluginsController.set_active_connection(currentConnection)
        sidebarWidth = connectionManager.app_state.sidebar_width()
        sidebarCollapsed = connectionManager.app_state.sidebar_collapsed()
        const geometry = connectionManager.app_state.window_geometry()
        if (geometry.length === 4) {
            x = geometry[0]
            y = geometry[1]
            width = geometry[2]
            height = geometry[3]
        }
    }
    onClosing: close => {
        if (connectionManager.database_editor.dirty && !closeConfirmed) {
            close.accepted = false
            unsavedDialog.open()
            return
        }
        connectionManager.app_state.save_window_geometry(x, y, width, height)
    }

    // The actions have no menu bar to register their shortcuts
    Shortcut { sequence: "Ctrl+\\"; onActivated: mainWindow.toggleSidebar() }
    Shortcut { sequences: ["Ctrl+K", "Ctrl+Shift+P"]; onActivated: Actions.commandPalette.trigger() }
    Shortcut { sequences: [StandardKey.HelpContents]; onActivated: Actions.help.trigger() }
    // Switch between open connections (next / previous), like browser tabs
    Shortcut { sequences: ["Ctrl+Tab", "Ctrl+PgDown"]; onActivated: mainWindow.switchConnection(1) }
    Shortcut { sequences: ["Ctrl+Shift+Tab", "Ctrl+PgUp"]; onActivated: mainWindow.switchConnection(-1) }
    Shortcut { sequences: [StandardKey.New]; onActivated: Actions.newConnection.trigger() }
    Shortcut { sequences: [StandardKey.Open]; onActivated: Actions.openLogFile.trigger() }
    Shortcut { sequences: [StandardKey.Close]; enabled: Actions.closeConnection.enabled; onActivated: Actions.closeConnection.trigger() }
    Shortcut { sequences: [StandardKey.Copy]; enabled: Actions.copy.enabled; onActivated: Actions.copy.trigger() }
    Shortcut { sequences: [StandardKey.SelectAll]; enabled: Actions.selectAll.enabled; onActivated: Actions.selectAll.trigger() }
    Shortcut { sequences: [StandardKey.Preferences]; onActivated: Actions.preferences.trigger() }
    Shortcut { sequences: [StandardKey.Quit]; onActivated: Actions.exit.trigger() }
    Shortcut { sequence: "Ctrl+Shift+O"; onActivated: Actions.openWorkspace.trigger() }
    Shortcut { sequences: [StandardKey.Save]; enabled: Actions.saveWorkspace.enabled; onActivated: Actions.saveWorkspace.trigger() }
    Shortcut { sequences: [StandardKey.SaveAs]; enabled: Actions.saveWorkspaceAs.enabled; onActivated: Actions.saveWorkspaceAs.trigger() }

    // Workspaces
    property var pendingWorkspace: null  // Opening it replaces the connections: confirmed first

    function openWorkspace(open) {
        if (connectionManager.connections.length === 0) {
            finishOpeningWorkspace(open())
            return
        }
        pendingWorkspace = open
        replaceDialog.open()
    }

    function finishOpeningWorkspace(problems) {
        if (problems)
            for (const problem of problems.split("\n"))
                mainWindow.notify(problem)
        mainWindow.tool = ""
        mainWindow.selectedIndex = connectionManager.workspace_current()
    }

    function saveWorkspace(url) {
        const error = connectionManager.save_workspace(url, mainWindow.currentIndex)
        if (error)
            mainWindow.notify(error)
    }

    FileChooser {
        id: openWorkspaceDialog
        title: qsTr("Open workspace")
        fileMode: FileChooser.OpenFile
        nameFilters: connectionManager.workspace_filters
        onAccepted: mainWindow.openWorkspace(() => connectionManager.open_workspace(selectedFile))
    }

    FileChooser {
        id: saveWorkspaceDialog
        title: qsTr("Save workspace")
        fileMode: FileChooser.SaveFile
        nameFilters: connectionManager.workspace_filters
        defaultSuffix: "cxw"
        onAccepted: mainWindow.saveWorkspace(selectedFile)
    }

    Dialog {
        id: replaceDialog
        title: qsTr("Open workspace")
        modal: true
        anchors.centerIn: Overlay.overlay
        standardButtons: Dialog.Open | Dialog.Cancel
        Label {
            text: qsTr("The open connections are closed and replaced by those of the workspace.")
        }
        onAccepted: {
            const open = mainWindow.pendingWorkspace
            mainWindow.pendingWorkspace = null
            if (open)
                mainWindow.finishOpeningWorkspace(open())
        }
        onRejected: mainWindow.pendingWorkspace = null
    }

    Connections {
        target: Actions.openWorkspace
        function onTriggered() {
            openWorkspaceDialog.open()
        }
    }

    Connections {
        target: Actions.saveWorkspace
        function onTriggered() {
            if (connectionManager.workspace_file) {
                const error = connectionManager.save_current_workspace(mainWindow.currentIndex)
                if (error)
                    mainWindow.notify(error)
            } else {
                saveWorkspaceDialog.open()
            }
        }
    }

    Connections {
        target: Actions.saveWorkspaceAs
        function onTriggered() {
            saveWorkspaceDialog.open()
        }
    }

    Connections {
        target: Actions
        function onOpenRecentWorkspace(index) {
            mainWindow.openWorkspace(() => connectionManager.open_recent_workspace(index))
        }
    }

    RowLayout {
        anchors.fill: parent
        spacing: 0

        Sidebar {
            id: sidebar
            connections: connectionManager.connections
            currentConnection: mainWindow.currentIndex
            pages: mainWindow.currentConnectionView ? mainWindow.currentConnectionView.pages : []
            currentPage: mainWindow.currentConnectionView ? mainWindow.currentConnectionView.page : ""
            pageActivity: mainWindow.currentConnectionView ? mainWindow.currentConnectionView.pageActivity : ({})
            currentTool: mainWindow.tool
            collapsed: mainWindow.sidebarCollapsed
            onConnectionSelected: index => {
                mainWindow.selectedIndex = index
                mainWindow.tool = ""
            }
            onPageSelected: page => {
                mainWindow.currentConnectionView.page = page
                mainWindow.tool = ""
            }
            onToolSelected: tool => mainWindow.tool = tool
            onHomeSelected: mainWindow.tool = "welcome"
            clip: true
            Layout.fillHeight: true
            Layout.minimumWidth: 0
            Layout.preferredWidth: mainWindow.sidebarCollapsed ? mainWindow.collapsedSidebarWidth
                : Math.max(connectionManager.app_state.min_sidebar_width,
                           Math.min(mainWindow.maximumSidebarWidth, mainWindow.sidebarWidth))
            // Animate only the collapse/reveal; drag-resizing stays immediate (sidebarAnimating is false then)
            Behavior on Layout.preferredWidth {
                enabled: mainWindow.sidebarAnimating
                NumberAnimation {
                    duration: 180
                    easing.type: Easing.OutCubic
                    onRunningChanged: if (!running) mainWindow.sidebarAnimating = false
                }
            }
        }

        ColumnLayout {
            spacing: 0
            Layout.fillWidth: true
            Layout.fillHeight: true

            TopBar {
                connection: mainWindow.tool === "" ? mainWindow.currentConnection : null
                title: mainWindow.tool === "database-editor" ? qsTr("Database editor")
                    : mainWindow.tool === "compare" ? qsTr("Compare recordings")
                    : mainWindow.tool === "ethercat" ? qsTr("EtherCAT (CoE)")
                    : mainWindow.tool === "physical-io" ? qsTr("Physical I/O")
                    : mainWindow.tool === "hil-io" ? qsTr("HIL I/O")
                    : mainWindow.tool === "doip" ? qsTr("DoIP")
                    : mainWindow.tool === "someip" ? qsTr("SOME/IP")
                    : mainWindow.tool === "ethernet" ? qsTr("Ethernet capture")
                    : mainWindow.tool === "flexray" ? qsTr("FlexRay")
                    : mainWindow.tool === "gateway" ? qsTr("Bus gateway")
                    : mainWindow.tool === "setup" ? qsTr("Measurement setup")
                    : mainWindow.tool === "multi-bus" ? qsTr("Multi-bus trace")
                    : mainWindow.pluginViewTitle(mainWindow.tool)
                pageTitle: mainWindow.tool === "database-editor" ? connectionManager.database_editor.file_name
                    : mainWindow.tool === "compare" ? compareView.pageTitle
                    : mainWindow.tool === "ethercat" ? etherCatView.pageTitle
                    : mainWindow.tool === "physical-io" ? physicalIoView.pageTitle
                    : mainWindow.tool === "hil-io" ? hilIoView.pageTitle
                    : mainWindow.tool === "doip" ? doipView.pageTitle
                    : mainWindow.tool === "someip" ? someIpView.pageTitle
                    : mainWindow.tool === "ethernet" ? ethernetView.pageTitle
                    : mainWindow.tool === "flexray" ? flexRayView.pageTitle
                    : mainWindow.tool === "gateway" ? gatewayView.pageTitle
                    : mainWindow.tool === "setup" ? setupView.pageTitle
                    : mainWindow.tool === "multi-bus" ? multiBusView.pageTitle
                    : (mainWindow.tool === "" && mainWindow.currentConnectionView)
                        ? mainWindow.currentConnectionView.pageTitle : ""
                notifications: mainWindow.notifications
                onClearNotifications: mainWindow.notifications = []
                sidebarCollapsed: mainWindow.sidebarCollapsed
                onToggleSidebar: mainWindow.toggleSidebar()
                Layout.fillWidth: true
            }

            DatabaseEditorView {
                id: databaseEditorView
                visible: mainWindow.tool === "database-editor"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24
            }

            MultiBusView {
                id: multiBusView
                visible: mainWindow.tool === "multi-bus"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24
            }

            CompareView {
                id: compareView
                visible: mainWindow.tool === "compare"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24
            }

            EtherCatView {
                id: etherCatView
                visible: mainWindow.tool === "ethercat"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24
            }

            PhysicalIoView {
                id: physicalIoView
                visible: mainWindow.tool === "physical-io"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24
            }

            HilIoView {
                id: hilIoView
                visible: mainWindow.tool === "hil-io"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24
            }

            FlexRayView {
                id: flexRayView
                visible: mainWindow.tool === "flexray"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24
            }

            DoipView {
                id: doipView
                visible: mainWindow.tool === "doip"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24
            }

            SomeIpView {
                id: someIpView
                visible: mainWindow.tool === "someip"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24
            }

            EthernetView {
                id: ethernetView
                visible: mainWindow.tool === "ethernet"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24
            }

            GatewayView {
                id: gatewayView
                visible: mainWindow.tool === "gateway"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24
            }

            // Views added by plugins (PluginContext.add_view), as tool pages "plugin:<key>"
            Repeater {
                model: pluginsController.views
                PluginViewPage {
                    required property var modelData
                    view: modelData
                    visible: mainWindow.tool === "plugin:" + modelData.key
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    Layout.margins: 24
                }
            }

            MeasurementSetupView {
                id: setupView
                visible: mainWindow.tool === "setup"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24
                onShowTool: tool => mainWindow.tool = tool
                onShowPage: (connection, page) => {
                    mainWindow.selectedIndex = connection
                    mainWindow.tool = ""
                    if (mainWindow.currentConnectionView)
                        mainWindow.currentConnectionView.page = page
                }
            }

            // A plain Item with anchored, visibility-toggled views rather than a StackLayout: a StackLayout does
            // not reliably resize its current child when the Repeater's model changes (e.g. after closing a
            // connection), which left the view squeezed to its implicit width.
            Item {
                visible: mainWindow.tool === "" && connectionManager.connections.length > 0
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24

                Repeater {
                    id: connectionViews
                    model: connectionManager.connections
                    ConnectionView {
                        required property var modelData
                        required property int index
                        connection: modelData
                        anchors.fill: parent
                        visible: index === mainWindow.currentIndex
                    }
                }
            }

            WelcomeView {
                visible: mainWindow.tool === "welcome"
                    || (mainWindow.tool === "" && connectionManager.connections.length === 0)
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.margins: 24
            }

            // Status line
            Rectangle {
                visible: mainWindow.tool === "" && mainWindow.currentConnection !== null
                color: Theme.surface
                Layout.fillWidth: true
                Layout.preferredHeight: 30
                Label {
                    anchors.fill: parent
                    anchors.leftMargin: 24
                    verticalAlignment: Text.AlignVCenter
                    color: Theme.muted
                    elide: Text.ElideRight
                    text: {
                        const connection = mainWindow.currentConnection
                        if (!connection)
                            return ""
                        let parts = [connection.description, connection.state, qsTr("%1 frames").arg(connection.frame_count)]
                        if (connection.connected) {
                            parts.push(qsTr("Rx %1/s  Tx %2/s").arg(connection.rx_rate.toFixed(0)).arg(connection.tx_rate.toFixed(0)))
                            if (connection.bus_load >= 0)
                                parts.push(qsTr("load %1%").arg(connection.bus_load.toFixed(1)))
                            if (connection.bus_state)
                                parts.push(qsTr("bus %1").arg(connection.bus_state))
                        }
                        if (connection.error_frames > 0)
                            parts.push(qsTr("%1 error frames").arg(connection.error_frames))
                        if (connection.dropped_frames > 0)
                            parts.push(qsTr("%1 frames lost").arg(connection.dropped_frames))
                        if (connection.protocol !== "Raw")
                            parts.push(connection.protocol)
                        if (connection.database_file)
                            parts.push(qsTr("DB: %1").arg(connection.database_file.split(/[\\/]/).pop()))
                        if (connection.recording)
                            parts.push(qsTr("● recording to %1").arg(connection.recording_file))
                        return parts.join("  —  ")
                    }
                }
            }
        }
    }

    // Drag the right edge of the sidebar to resize it; a double click restores the default width
    Item {
        id: sidebarHandle
        x: sidebar.width - width / 2
        width: 8
        height: parent.height
        z: 50
        visible: !mainWindow.sidebarCollapsed
        readonly property bool engaged: sidebarHover.hovered || sidebarDrag.active

        Rectangle {
            anchors.horizontalCenter: parent.horizontalCenter
            width: 2
            height: parent.height
            color: Theme.accent
            opacity: sidebarHandle.engaged ? 0.8 : 0
            Behavior on opacity { NumberAnimation { duration: 120 } }
        }
        HoverHandler {
            id: sidebarHover
            cursorShape: Qt.SplitHCursor
        }
        DragHandler {
            id: sidebarDrag
            target: null
            yAxis.enabled: false
            property int startWidth
            onActiveChanged: {
                if (active)
                    startWidth = sidebar.width
                else
                    connectionManager.app_state.set_sidebar_width(mainWindow.sidebarWidth)
            }
            onTranslationChanged: if (active) mainWindow.sidebarWidth = Math.round(Math.max(
                connectionManager.app_state.min_sidebar_width,
                Math.min(mainWindow.maximumSidebarWidth, startWidth + translation.x)))
        }
        TapHandler {
            onDoubleTapped: {
                mainWindow.sidebarWidth = Theme.sidebarWidth
                connectionManager.app_state.set_sidebar_width(Theme.sidebarWidth)
            }
        }
        ToolTip.visible: sidebarHover.hovered && !sidebarDrag.active
        ToolTip.delay: 800
        ToolTip.text: qsTr("Drag to resize, double-click to reset")
    }

    // Resizing along the edges and corners, as the window has no frame
    component ResizeEdge: Item {
        id: edge
        required property int edges
        property int cursor: Qt.ArrowCursor
        z: 100
        HoverHandler { cursorShape: edge.cursor }
        DragHandler {
            target: null
            onActiveChanged: if (active) mainWindow.startSystemResize(edge.edges)
        }
    }
    readonly property int resizeMargin: mainWindow.visibility === Window.Maximized ? 0 : 5
    ResizeEdge { edges: Qt.LeftEdge; cursor: Qt.SizeHorCursor; x: 0; y: mainWindow.resizeMargin; width: mainWindow.resizeMargin; height: parent.height - 2 * mainWindow.resizeMargin }
    ResizeEdge { edges: Qt.RightEdge; cursor: Qt.SizeHorCursor; x: parent.width - width; y: mainWindow.resizeMargin; width: mainWindow.resizeMargin; height: parent.height - 2 * mainWindow.resizeMargin }
    ResizeEdge { edges: Qt.TopEdge; cursor: Qt.SizeVerCursor; x: mainWindow.resizeMargin; y: 0; width: parent.width - 2 * mainWindow.resizeMargin; height: mainWindow.resizeMargin }
    ResizeEdge { edges: Qt.BottomEdge; cursor: Qt.SizeVerCursor; x: mainWindow.resizeMargin; y: parent.height - height; width: parent.width - 2 * mainWindow.resizeMargin; height: mainWindow.resizeMargin }
    ResizeEdge { edges: Qt.LeftEdge | Qt.TopEdge; cursor: Qt.SizeFDiagCursor; width: mainWindow.resizeMargin * 2; height: width }
    ResizeEdge { edges: Qt.RightEdge | Qt.TopEdge; cursor: Qt.SizeBDiagCursor; x: parent.width - width; width: mainWindow.resizeMargin * 2; height: width }
    ResizeEdge { edges: Qt.LeftEdge | Qt.BottomEdge; cursor: Qt.SizeBDiagCursor; y: parent.height - height; width: mainWindow.resizeMargin * 2; height: width }
    ResizeEdge { edges: Qt.RightEdge | Qt.BottomEdge; cursor: Qt.SizeFDiagCursor; x: parent.width - width; y: parent.height - height; width: mainWindow.resizeMargin * 2; height: width }

    // Error toast; the messages are kept in the notifications of the top bar
    Rectangle {
        id: toast
        property alias text: toastLabel.text
        function show(message) {
            text = message
            opacity = 1
            toastTimer.restart()
        }
        anchors.bottom: parent.bottom
        anchors.right: parent.right
        anchors.margins: 40
        width: Math.min(460, toastLabel.implicitWidth + 32)
        height: toastLabel.implicitHeight + 24
        radius: Theme.smallRadius
        color: Theme.card
        border.color: Theme.danger
        opacity: 0
        visible: opacity > 0
        Behavior on opacity { NumberAnimation { duration: 200 } }
        Label {
            id: toastLabel
            anchors.fill: parent
            anchors.margins: 12
            color: Theme.text
            wrapMode: Text.Wrap
        }
        MouseArea {
            anchors.fill: parent
            onClicked: toast.opacity = 0
        }
        Timer {
            id: toastTimer
            interval: 6000
            onTriggered: toast.opacity = 0
        }
    }

    AboutDialog {
        id: aboutDialog
    }

    NewConnectionDialog {
        id: newConnectionDialog
    }

    ReplayDialog {
        id: replayDialog
    }

    PreferencesDialog {
        id: preferencesDialog
    }

    SecurityManagerDialog {
        id: securityManagerDialog
    }

    PluginsDialog {
        id: pluginsDialog
    }

    // Keyboard shortcuts of plugin commands
    Instantiator {
        model: pluginsController.actions
        delegate: Shortcut {
            required property var modelData
            sequence: modelData.shortcut
            enabled: modelData.shortcut !== ""
            onActivated: mainWindow.runPluginAction(modelData.key)
        }
    }

    Connections {
        target: pluginsController
        // A disabled plugin's view disappears: leave its page
        function onViews_changed() {
            if (mainWindow.tool.startsWith("plugin:") && mainWindow.pluginViewTitle(mainWindow.tool) === "")
                mainWindow.tool = ""
        }
        function onDiagnostics_consent_requested(plugin, where) {
            diagnosticsConsentDialog.plugin = plugin
            diagnosticsConsentDialog.where = where
            diagnosticsConsentDialog.open()
        }
    }

    // Plugin diagnostic requests go to the selected connection
    onCurrentConnectionChanged: pluginsController.set_active_connection(currentConnection)

    Dialog {
        id: diagnosticsConsentDialog
        property string plugin: ""
        property string where: ""
        property bool answered: false
        title: qsTr("Diagnostic requests")
        modal: true
        anchors.centerIn: Overlay.overlay
        width: Math.min(480, Overlay.overlay.width - 48)
        standardButtons: Dialog.Yes | Dialog.No
        onAboutToShow: answered = false
        Label {
            width: diagnosticsConsentDialog.availableWidth
            wrapMode: Text.Wrap
            text: qsTr("The plugin %1 wants to send diagnostic requests on %2. Allow it? The answer is remembered; "
                       + "change it in Plugins.").arg(diagnosticsConsentDialog.plugin).arg(diagnosticsConsentDialog.where)
        }
        onAccepted: { answered = true; pluginsController.answer_diagnostics_consent(true) }
        onRejected: { answered = true; pluginsController.answer_diagnostics_consent(false) }
        onClosed: if (!answered) pluginsController.answer_diagnostics_consent(false)
    }

    ConvertDatabaseDialog {
        id: convertDatabaseDialog
    }

    Connections {
        target: connectionManager
        function onError_occurred(message) {
            mainWindow.notify(message)
        }
        function onConnections_changed() {
            mainWindow.selectedIndex = connectionManager.connections.length - 1
            // A connection was just added (e.g. from the welcome page): show it instead of the welcome page
            if (mainWindow.tool === "welcome" && connectionManager.connections.length > mainWindow.connectionCount)
                mainWindow.tool = ""
            mainWindow.connectionCount = connectionManager.connections.length
        }
    }

    Connections {
        target: Actions.about
        function onTriggered() {
            aboutDialog.open();
        }
    }

    Connections {
        target: Actions.systemReport
        function onTriggered() {
            // Copied at once, or after the channel detection it needs first (system_report_copied)
            if (!connectionManager.copy_system_report())
                mainWindow.notify(qsTr("Detecting the CAN channels for the system report…"))
        }
    }

    Connections {
        target: connectionManager
        function onSystem_report_copied() {
            mainWindow.notify(qsTr("System report copied to the clipboard: paste it into your bug report"))
        }
    }

    Connections {
        target: Actions.help
        function onTriggered() {
            helpController.open_tool(mainWindow.currentHelpKey())
        }
    }

    Connections {
        target: Actions.newConnection
        function onTriggered() {
            newConnectionDialog.open()
        }
    }

    Connections {
        target: Actions.openLogFile
        function onTriggered() {
            replayDialog.open()
        }
    }

    Connections {
        target: Actions.closeConnection
        function onTriggered() {
            connectionManager.remove_connection(mainWindow.currentIndex)
        }
    }

    Connections {
        target: Actions.copy
        function onTriggered() {
            const view = mainWindow.currentView()
            if (view)
                view.copySelection()
        }
    }

    Connections {
        target: Actions.selectAll
        function onTriggered() {
            const view = mainWindow.currentView()
            if (view)
                view.selectAll()
        }
    }

    Connections {
        target: Actions.editDatabase
        function onTriggered() {
            mainWindow.tool = "database-editor"
        }
    }

    Connections {
        target: Actions
        function onEditDatabaseFile(path) {
            mainWindow.tool = "database-editor"
            databaseEditorView.openPath(path)
        }
        function onShowTool(tool) {
            mainWindow.tool = tool
        }
    }

    Dialog {
        id: unsavedDialog
        title: qsTr("Unsaved database changes")
        modal: true
        anchors.centerIn: Overlay.overlay
        width: Math.min(460, Overlay.overlay.width - 48)
        standardButtons: Dialog.Save | Dialog.Discard | Dialog.Cancel
        Label {
            width: unsavedDialog.availableWidth
            wrapMode: Text.Wrap
            text: qsTr("Save the changes to %1 before quitting?").arg(connectionManager.database_editor.file_name)
        }
        onAccepted: {
            const editor = connectionManager.database_editor
            const error = editor.writable ? editor.save() : qsTr("Use \"Save as\" in the database editor first")
            if (error) {
                mainWindow.tool = "database-editor"
                mainWindow.notify(error)
                return
            }
            mainWindow.closeConfirmed = true
            mainWindow.close()
        }
        onDiscarded: {
            close()
            mainWindow.closeConfirmed = true
            mainWindow.close()
        }
    }

    Connections {
        target: Actions.convertDatabase
        function onTriggered() {
            convertDatabaseDialog.open()
        }
    }

    Connections {
        target: Actions.preferences
        function onTriggered() {
            preferencesDialog.open()
        }
    }

    Connections {
        target: Actions.securityManager
        function onTriggered() {
            securityManagerDialog.open()
        }
    }

    Connections {
        target: Actions.plugins
        function onTriggered() {
            pluginsDialog.open()
        }
    }

    UpdateDialog {
        id: updateDialog
        parent: Overlay.overlay
    }

    Connections {
        target: Actions.checkForUpdates
        function onTriggered() {
            // An update found already is shown at once; otherwise check now
            if (connectionManager.updates.state === "available")
                updateDialog.open()
            else
                updateDialog.checkNow()
        }
    }

    Connections {
        target: connectionManager.updates
        function onUpdate_available(version) {
            mainWindow.notify(qsTr("CANExplorer %1 is available: ⋮ → Check for Updates…").arg(version))
        }
    }

    CommandPalette {
        id: commandPalette
        parent: Overlay.overlay
        provider: mainWindow.paletteCommands
    }

    HelpView {
        id: helpView
        parent: Overlay.overlay
        controller: helpController
    }

    Connections {
        target: Actions.commandPalette
        function onTriggered() {
            commandPalette.open()
        }
    }

    Connections {
        target: Actions.exit
        function onTriggered() {
            mainWindow.close()
        }
    }
}
