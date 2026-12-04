import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0
import QtQml.Models 2.15


ColumnLayout {
    id: root
    required property var model
    // Width per column in pixels; 0 makes the column fill the remaining space
    required property var columnWidths
    // Keep the newest row visible as rows arrive, also while rows are selected (the selection follows its rows)
    property bool autoScroll: false
    // Clicking a column header calls model.sort_by(column)
    property bool sortable: false
    // Columns hidden with the column chooser (right click on the header), by index
    property var hiddenColumns: []
    readonly property alias selectionModel: selection
    readonly property int currentRow: selection.hasSelection ? selection.currentIndex.row : -1

    // Right click on a row (selected first, when it was not)
    signal contextMenuRequested(int row)
    // showRow() jumped to a row while auto-scrolling; the owner should switch auto-scroll off, or the newest rows
    // would push the shown row out of view at once
    signal autoScrollInterrupted()
    // The column chooser changed the hidden columns; the owner stores them (e.g. in the preferences)
    signal hiddenColumnsEdited(var columns)
    // A row was clicked (not moved by showRow), e.g. to move the shared time cursor
    signal rowClicked(int row)

    // A click on a row, as in a file manager: a click selects the row, Ctrl+click adds or removes it, Shift+click
    // selects the range from the current row (the anchor, which stays put) to it, Ctrl+Shift+click adds that range.
    // A right click keeps a selection that includes the row, so the context menu acts on the whole group.
    function selectRow(row, selected, modifiers, right) {
        const index = root.model.index(row, 0)
        const shift = modifiers & Qt.ShiftModifier
        const control = modifiers & Qt.ControlModifier
        const anchor = selection.currentIndex.valid ? selection.currentIndex.row : -1
        if (shift && anchor >= 0) {
            root.model.select_rows(selection, anchor, row, !!control)
        } else if (control && !right) {
            selection.setCurrentIndex(index, ItemSelectionModel.Toggle | ItemSelectionModel.Rows)
        } else if (!(right && selected)) {
            selection.setCurrentIndex(index, ItemSelectionModel.ClearAndSelect | ItemSelectionModel.Rows)
        }
        tableView.forceActiveFocus()
        root.rowClicked(row)
    }

    function isRowSelected(row) {
        return row >= 0 && row < tableView.rows && selection.isSelected(root.model.index(row, 0))
    }

    // Select a row without scrolling or interrupting auto-scroll (another view moved the shared cursor)
    function markRow(row) {
        if (row < 0 || row >= tableView.rows)
            return
        selection.setCurrentIndex(root.model.index(row, 0), ItemSelectionModel.ClearAndSelect | ItemSelectionModel.Rows)
        if (!root.autoScroll)
            tableView.positionViewAtRow(row, TableView.Contain)
    }

    // Select a row and scroll to it, e.g. for a search result or a bookmark
    function showRow(row) {
        if (row < 0 || row >= tableView.rows)
            return
        const index = root.model.index(row, 0)
        selection.setCurrentIndex(index, ItemSelectionModel.ClearAndSelect | ItemSelectionModel.Rows)
        if (root.autoScroll)
            root.autoScrollInterrupted()
        tableView.positionViewAtRow(row, TableView.Contain)
    }

    function copySelection() {
        return root.model.copy_selection(selection)
    }

    function selectAll() {
        root.model.select_all(selection)
    }

    readonly property int minimumColumnWidth: 30

    function isHidden(column) {
        return root.hiddenColumns.indexOf(column) >= 0
    }

    function setColumnHidden(column, hidden) {
        const columns = root.hiddenColumns.filter(other => other !== column)
        if (hidden)
            columns.push(column)
        root.hiddenColumnsEdited(columns.sort((a, b) => a - b))
    }

    // Width of a column: as dragged by the user, else as configured; the filling column takes the rest
    function columnWidth(column) {
        if (root.isHidden(column))
            return 0
        const explicit = tableView.explicitColumnWidth(column)
        if (explicit >= 0)
            return explicit
        const width = root.columnWidths[column]
        if (width !== 0)
            return width
        let used = 0
        for (let other = 0; other < root.columnWidths.length; ++other) {
            if (other !== column && !root.isHidden(other)) {
                const dragged = tableView.explicitColumnWidth(other)
                used += dragged >= 0 ? dragged : root.columnWidths[other]
            }
        }
        return Math.max(250, tableView.width - used)
    }

    function setColumnWidth(column, width) {
        tableView.setColumnWidth(column, Math.max(root.minimumColumnWidth, Math.round(width)))
    }

    // Back to the configured widths
    function resetColumnWidths() {
        tableView.clearColumnWidths()
    }

    spacing: 0

    HorizontalHeaderView {
        id: header
        syncView: tableView
        clip: true
        Layout.fillWidth: true
        delegate: Rectangle {
            id: headerCell
            required property string display
            required property int column
            // The model marks the sorted column with ▲ or ▼ after its name; drawn as a chevron here
            readonly property bool sorted: /[▲▼]$/.test(display)
            readonly property bool descending: display.endsWith("▼")
            implicitHeight: 36
            implicitWidth: headerLabel.implicitWidth + (sorted ? sortChevron.width + 4 : 0) + 16
            color: root.sortable && headerHover.hovered ? Qt.lighter(Theme.cardAlt, Theme.dark ? 1.25 : 0.97) : Theme.cardAlt
            Label {
                id: headerLabel
                anchors.fill: parent
                leftPadding: 8
                rightPadding: headerCell.sorted ? sortChevron.width + 8 : 0
                text: headerCell.sorted ? headerCell.display.replace(/ ?[▲▼]$/, "") : headerCell.display
                color: headerCell.sorted ? Theme.accent : Theme.muted
                font.bold: true
                elide: Text.ElideRight
                verticalAlignment: Text.AlignVCenter
            }
            Chevron {
                id: sortChevron
                visible: headerCell.sorted
                x: Math.min(headerLabel.leftPadding + headerLabel.contentWidth + 4, headerCell.width - width - 6)
                anchors.verticalCenter: parent.verticalCenter
                width: 12
                height: 12
                rotation: headerCell.descending ? 0 : 180
                color: Theme.accent
            }
            Rectangle {
                anchors.bottom: parent.bottom
                width: parent.width
                height: 1
                color: Theme.border
            }
            HoverHandler {
                id: headerHover
                enabled: root.sortable
                cursorShape: Qt.PointingHandCursor
            }
            TapHandler {
                enabled: root.sortable
                onTapped: point => {
                    if (point.position.x < headerCell.width - resizeHandle.width)  // Not on the resize handle
                        root.model.sort_by(headerCell.column)
                }
            }
            // Right click: the column chooser
            TapHandler {
                acceptedButtons: Qt.RightButton
                onTapped: columnMenu.popup()
            }

            // Drag the right edge to resize the column; a double click restores its width
            Item {
                id: resizeHandle
                objectName: "columnResizeHandle"
                anchors.right: parent.right
                width: 8
                height: parent.height
                z: 1
                property real startWidth: 0
                Rectangle {
                    anchors.horizontalCenter: parent.horizontalCenter
                    anchors.verticalCenter: parent.verticalCenter
                    width: 1
                    height: parent.height * 0.5
                    color: resizeHover.hovered || resizeDrag.active ? Theme.accent : Theme.border
                }
                HoverHandler {
                    id: resizeHover
                    cursorShape: Qt.SplitHCursor
                }
                DragHandler {
                    id: resizeDrag
                    target: null
                    xAxis.enabled: true
                    yAxis.enabled: false
                    cursorShape: Qt.SplitHCursor
                    onActiveChanged: {
                        if (active)
                            resizeHandle.startWidth = root.columnWidth(headerCell.column)  // Also without rows
                    }
                    onTranslationChanged: {
                        if (active)
                            root.setColumnWidth(headerCell.column, resizeHandle.startWidth + translation.x)
                    }
                }
                TapHandler {
                    onDoubleTapped: tableView.setColumnWidth(headerCell.column, -1)
                }
            }
        }
    }

    // Shows or hides columns; the last visible column cannot be hidden
    Menu {
        id: columnMenu
        title: qsTr("Columns")
        Instantiator {
            model: root.model ? root.model.column_names : []
            delegate: MenuItem {
                required property string modelData
                required property int index
                text: modelData
                checkable: true
                checked: !root.isHidden(index)
                enabled: !checked || root.hiddenColumns.length < root.columnWidths.length - 1
                onTriggered: root.setColumnHidden(index, !checked)
            }
            onObjectAdded: (index, object) => columnMenu.insertItem(index, object)
            onObjectRemoved: (index, object) => columnMenu.removeItem(object)
        }
        MenuSeparator {}
        MenuItem {
            text: qsTr("Show all columns")
            enabled: root.hiddenColumns.length > 0
            onTriggered: root.hiddenColumnsEdited([])
        }
    }

    TableView {
        id: tableView
        model: root.model
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        selectionModel: ItemSelectionModel { id: selection }
        selectionBehavior: TableView.SelectRows
        selectionMode: TableView.ExtendedSelection
        // Clicks are handled by the delegates (clickRow); the built-in handling cleared the selection on a click
        pointerNavigationEnabled: false
        Layout.fillWidth: true
        Layout.fillHeight: true
        ScrollBar.vertical: ScrollBar {}
        ScrollBar.horizontal: ScrollBar {}
        columnWidthProvider: column => root.columnWidth(column)
        onWidthChanged: forceLayout()
        Connections {
            target: root
            function onColumnWidthsChanged() { tableView.forceLayout() }
            function onHiddenColumnsChanged() { tableView.forceLayout() }
        }
        // Auto-scroll pins the view to the bottom of the content: moving contentY scrolls incrementally (only the
        // rows coming into view are loaded), where positionViewAtRow() relayouts the table every time and stutters.
        // When full, the trace drops rows at the top as fast as new ones arrive: the content height stays, and the
        // pinned view shows the newest rows without moving.
        onContentHeightChanged: if (root.autoScroll) root.scrollToEnd()
        onHeightChanged: if (root.autoScroll) root.scrollToEnd()

        delegate: Rectangle {
            id: cell
            required property string display
            required property int textAlignment
            required property bool richText
            required property bool selected
            required property bool bookmarked
            required property int row
            required property int column
            // Row roles of the frame models (gui/models.py FrameTableModel)
            required property string rowColor
            required property bool muted
            required property string badge
            required property int expandState  // 0 none, 1 collapsed, 2 expanded, 3 child row
            required property string cellColor
            readonly property bool expandable: column === 0 && (expandState === 1 || expandState === 2)
            implicitHeight: label.implicitHeight + 4
            color: selected ? Theme.alpha(Theme.accent, 0.35)
                 : rowColor ? Theme.alpha(rowColor, 0.22)
                 : expandState === 3 ? Theme.alpha(Theme.cardAlt, 0.35)
                 : row % 2 ? Theme.alpha(Theme.cardAlt, 0.6) : "transparent"

            Label {
                id: label
                anchors.fill: parent
                text: parent.display
                textFormat: parent.richText ? Text.StyledText : Text.PlainText
                color: cell.cellColor === "danger" ? Theme.danger : cell.cellColor === "warning" ? Theme.warning
                     : cell.cellColor === "success" ? Theme.success : cell.muted ? Theme.muted : Theme.text
                opacity: cell.muted && !cell.selected ? 0.6 : 1.0
                font.family: "monospace"
                font.bold: cell.cellColor !== "" && cell.cellColor !== "success"
                elide: Text.ElideRight
                padding: 3
                leftPadding: cell.expandable || cell.badge ? 8 + (cell.expandable ? 16 : 0) : 8
                rightPadding: cell.badge ? badgePill.width + 6 : 3
                horizontalAlignment: parent.textAlignment & Qt.AlignHorizontal_Mask
                verticalAlignment: Text.AlignVCenter
            }

            // Expands a frame of a database message into its signals
            Chevron {
                id: chevron
                visible: cell.expandable
                anchors.left: parent.left
                anchors.leftMargin: 6
                anchors.verticalCenter: parent.verticalCenter
                rotation: cell.expandState === 2 ? 0 : -90
                color: Theme.accent
                TapHandler {
                    onTapped: root.model.toggle_expanded(cell.row)
                }
                HoverHandler { cursorShape: Qt.PointingHandCursor }
            }

            // E.g. NEW for identifiers first seen after the baseline
            Rectangle {
                id: badgePill
                visible: cell.badge !== ""
                anchors.right: parent.right
                anchors.rightMargin: 3
                anchors.verticalCenter: parent.verticalCenter
                width: badgeLabel.implicitWidth + 10
                height: badgeLabel.implicitHeight + 2
                radius: height / 2
                color: Theme.alpha(Theme.success, 0.25)
                Label {
                    id: badgeLabel
                    anchors.centerIn: parent
                    text: cell.badge
                    color: Theme.success
                    font.bold: true
                    font.pixelSize: 10
                }
            }

            // Bookmark marker at the start of the row
            Rectangle {
                visible: parent.bookmarked && parent.column === 0
                width: 4
                height: parent.height
                color: Theme.warning
            }

            // Selects on press, not on tap: a tap is cancelled when the pointer drifts past the drag threshold, the
            // button is held long, or the view starts to flick, which lost clicks. The context menu opens on release.
            TapHandler {
                id: rowTap
                property bool menuPending: false
                acceptedButtons: Qt.LeftButton | Qt.RightButton
                gesturePolicy: TapHandler.ReleaseWithinBounds
                onPressedChanged: {
                    if (pressed) {
                        // The handler's point carries the keyboard modifiers and buttons
                        const right = (point.pressedButtons & Qt.RightButton) !== 0
                        root.selectRow(parent.row, parent.selected, point.modifiers, right)
                        menuPending = right
                    } else if (menuPending) {
                        menuPending = false
                        root.contextMenuRequested(parent.row)
                    }
                }
            }
        }
    }

    function scrollToEnd() {
        tableView.contentY = Math.max(tableView.originY,
            tableView.originY + tableView.contentHeight - tableView.height + tableView.bottomMargin)
    }

    onAutoScrollChanged: if (autoScroll) scrollToEnd()
}
