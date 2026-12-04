import QtQuick
import QtQuick.Controls

// A tool button showing the drawn chevron instead of an arrow character: direction "down" (default), "up", "left"
// or "right", e.g. previous/next, move up/down, back/forward.
ToolButton {
    id: control
    property string direction: "down"

    contentItem: Item {
        implicitWidth: 16
        implicitHeight: 16
        Chevron {
            anchors.centerIn: parent
            rotation: ({ down: 0, up: 180, left: 90, right: -90 })[control.direction] ?? 0
            color: !control.enabled ? Theme.alpha(Theme.muted, 0.4) : control.hovered ? Theme.text : Theme.muted
        }
    }
}
