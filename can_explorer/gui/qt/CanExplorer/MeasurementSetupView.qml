import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0


// Measurement setup: how frames flow from what sends them, through each bus or playback, to the recordings and,
// behind the display filter, to the views; the gateway between connections. The boxes show and change the existing
// settings: start and stop, edit filters, add recordings; clicking a box's name opens its view.
ColumnLayout {
    id: root
    readonly property var setup: connectionManager.measurement_setup
    readonly property var graph: setup.graph
    // Nothing is built while the view is hidden
    readonly property var nodes: visible ? graph.nodes || [] : []
    readonly property var edges: visible ? graph.edges || [] : []
    readonly property int boxWidth: 250
    readonly property int boxHeight: 78
    readonly property int columnGap: 70
    readonly property int rowGap: 14
    readonly property string pageTitle: qsTr("%1 connection(s)").arg(connectionManager.connections.length)
    property string status: ""
    spacing: 8

    Binding {
        target: root.setup
        property: "active"
        value: root.visible
    }

    signal showPage(int connection, string page)
    signal showTool(string tool)

    function position(node) {
        return Qt.point(node.column * (boxWidth + columnGap), node.row * (boxHeight + rowGap))
    }

    function report(error) {
        root.status = error || ""
    }

    function toggle(node) {
        const result = root.setup.toggle(node.id)
        if (result === "record") {
            recordDialog.block = false
            recordDialog.connection = connectionManager.connections[node.connection]
            recordDialog.selectedFile = ""
            recordDialog.open()
        } else {
            report(result)
        }
    }

    Connections {
        target: root.setup
        function onOpen_requested(tool, connection, page) {
            if (tool === "record") {
                recordDialog.block = false
                recordDialog.connection = connectionManager.connections[connection]
                recordDialog.open()
            } else if (tool) {
                root.showTool(tool)
            } else {
                root.showPage(connection, page)
            }
        }
    }

    RowLayout {
        Layout.fillWidth: true
        Repeater {
            model: root.graph.columns || []
            Label {
                required property var modelData
                required property int index
                text: modelData
                color: Theme.muted
                font.bold: true
                Layout.preferredWidth: index < 3 ? root.boxWidth + root.columnGap : root.boxWidth
            }
        }
        Item { Layout.fillWidth: true }
    }

    Label {
        visible: root.nodes.length === 0
        text: qsTr("Open a connection or a log file: its bus, what sends onto it, its filters, recordings and views appear here.")
        color: Theme.muted
        wrapMode: Text.Wrap
        Layout.fillWidth: true
    }

    Label {
        text: root.status
        visible: text.length > 0
        color: Theme.danger
        wrapMode: Text.Wrap
        Layout.fillWidth: true
    }

    Flickable {
        id: flick
        clip: true
        contentWidth: 4 * root.boxWidth + 3 * root.columnGap
        contentHeight: Math.max(1, root.graph.rows || 0) * (root.boxHeight + root.rowGap)
        Layout.fillWidth: true
        Layout.fillHeight: true
        ScrollBar.vertical: ScrollBar {}
        ScrollBar.horizontal: ScrollBar {}

        // The flow between the boxes
        Canvas {
            id: canvas
            width: flick.contentWidth
            height: flick.contentHeight
            property var edges: root.edges
            onEdgesChanged: requestPaint()
            onWidthChanged: requestPaint()
            onHeightChanged: requestPaint()
            onPaint: {
                const context = getContext("2d")
                context.reset()
                const byId = {}
                for (const node of root.nodes)
                    byId[node.id] = node
                for (const edge of root.edges) {
                    const from = byId[edge.source], to = byId[edge.target]
                    if (!from || !to)
                        continue
                    const a = root.position(from), b = root.position(to)
                    const forward = to.column > from.column
                    const x1 = forward ? a.x + root.boxWidth : a.x
                    const x2 = forward ? b.x : b.x + root.boxWidth
                    const y1 = a.y + root.boxHeight / 2, y2 = b.y + root.boxHeight / 2
                    const bend = forward ? root.columnGap / 2 : -root.columnGap / 2
                    context.strokeStyle = edge.active ? String(Theme.accent) : String(Theme.border)
                    context.lineWidth = edge.active ? 2 : 1.2
                    context.setLineDash(edge.active ? [] : [5, 4])
                    context.beginPath()
                    context.moveTo(x1, y1)
                    context.bezierCurveTo(x1 + bend, y1, x2 - bend, y2, x2, y2)
                    context.stroke()
                    // Arrow head at the target
                    const direction = forward ? 1 : -1
                    context.setLineDash([])
                    context.beginPath()
                    context.moveTo(x2, y2)
                    context.lineTo(x2 - 8 * direction, y2 - 4)
                    context.lineTo(x2 - 8 * direction, y2 + 4)
                    context.closePath()
                    context.fillStyle = context.strokeStyle
                    context.fill()
                }
            }
        }

        Repeater {
            model: root.nodes
            delegate: Rectangle {
                id: box
                required property var modelData
                readonly property var node: modelData
                readonly property var edits: node.edit ? node.edit.split(",") : []
                property bool editing: false
                x: root.position(node).x
                y: root.position(node).y
                width: root.boxWidth
                height: root.boxHeight
                radius: Theme.smallRadius
                color: Theme.cardAlt
                border.color: node.active ? Theme.accent : Theme.border
                border.width: node.active ? 2 : 1

                ColumnLayout {
                    anchors.fill: parent
                    anchors.margins: 8
                    spacing: 2
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 6
                        StatusDot {
                            status: box.node.active ? "ok" : "idle"
                        }
                        Label {
                            text: box.node.label
                            font.bold: true
                            elide: Text.ElideRight
                            Layout.fillWidth: true
                            color: box.node.action ? Theme.accent : Theme.text
                            MouseArea {
                                anchors.fill: parent
                                enabled: box.node.action !== ""
                                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                                onClicked: root.setup.open(box.node.id)
                            }
                            ToolTip.visible: nameHover.hovered && box.node.action !== ""
                            ToolTip.text: qsTr("Open its settings")
                            HoverHandler { id: nameHover }
                        }
                        ToolButton {
                            visible: box.edits.indexOf("filter") >= 0
                            text: "⚲"
                            implicitHeight: 24
                            onClicked: box.editing = !box.editing
                            ToolTip.visible: hovered
                            ToolTip.text: qsTr("Edit the filter")
                        }
                        ToolButton {
                            visible: box.edits.indexOf("toggle") >= 0
                            text: box.node.active ? "■" : "▶"
                            implicitHeight: 24
                            onClicked: root.toggle(box.node)
                            ToolTip.visible: hovered
                            ToolTip.text: box.node.active ? qsTr("Stop") : qsTr("Start")
                        }
                        ToolButton {
                            visible: box.edits.indexOf("remove") >= 0
                            text: "✕"
                            implicitHeight: 24
                            onClicked: root.setup.remove(box.node.id)
                            ToolTip.visible: hovered
                            ToolTip.text: qsTr("Remove this recording")
                        }
                        ToolButton {
                            visible: box.node.kind === "source"
                            text: "+"
                            implicitHeight: 24
                            onClicked: {
                                recordDialog.block = true
                                recordDialog.blockConnection = box.node.connection
                                recordDialog.connection = connectionManager.connections[box.node.connection]
                                recordDialog.selectedFile = ""
                                recordDialog.open()
                            }
                            ToolTip.visible: hovered
                            ToolTip.text: qsTr("Add a recording with its own filter and trigger")
                        }
                    }
                    Label {
                        visible: !box.editing
                        text: box.node.detail
                        color: Theme.muted
                        font.pixelSize: 12
                        elide: Text.ElideRight
                        wrapMode: Text.Wrap
                        maximumLineCount: 2
                        Layout.fillWidth: true
                    }
                    TextField {
                        id: filterEdit
                        visible: box.editing
                        text: box.node.value
                        placeholderText: qsTr("e.g. 100-1FF !123 ext; empty: every frame")
                        Layout.fillWidth: true
                        onVisibleChanged: if (visible) { text = box.node.value; forceActiveFocus() }
                        onAccepted: {
                            const error = root.setup.set_filter(box.node.id, text)
                            root.report(error)
                            if (!error)
                                box.editing = false
                        }
                        Keys.onEscapePressed: box.editing = false
                    }
                }
            }
        }
    }

    RecordDialog {
        id: recordDialog
        connection: connectionManager.connections.length > 0 ? connectionManager.connections[0] : null
    }
}
