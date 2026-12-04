import QtQuick
import QtQuick.Layouts
import QtQuick.Templates as T

// Fusion's colours. In a layout a label keeps its natural width while there is room and shrinks when the window gets
// narrow: single-line text elides, wrapped text wraps. One that should stretch sets Layout.fillWidth and
// Layout.maximumWidth: Infinity. A label with a Layout.preferredWidth that does not stretch (a table column) keeps
// that width, so header and rows stay aligned.
T.Label {
    id: control

    color: control.palette.windowText
    linkColor: control.palette.link
    elide: control.wrapMode === Text.NoWrap ? Text.ElideRight : Text.ElideNone

    Layout.fillWidth: true
    Layout.minimumWidth: Layout.preferredWidth >= 0 && Layout.maximumWidth === Layout.preferredWidth
        ? Layout.preferredWidth : Math.min(implicitWidth, 40)
    Layout.maximumWidth: Layout.preferredWidth >= 0 ? Layout.preferredWidth : Math.ceil(implicitWidth)  // layouts round down
}
