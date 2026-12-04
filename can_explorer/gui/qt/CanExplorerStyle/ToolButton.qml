import QtQuick
import QtQuick.Controls.impl
import QtQuick.Layouts
import QtQuick.Templates as T
import CanExplorer

// In a layout it keeps its natural width while there is room and shrinks (eliding its text) when the window gets
// narrow, like Button (glyph-only buttons keep their width). One that should stretch sets Layout.fillWidth and Layout.maximumWidth: Infinity.
T.ToolButton {
    id: control
    readonly property bool hasIcon: control.icon.name.length > 0 || control.icon.source.toString().length > 0

    Layout.fillWidth: true
    // A glyph ("?", "🔔") cannot be shortened: only buttons with words shrink
    Layout.minimumWidth: control.text.length <= 2 ? implicitWidth : Math.min(implicitWidth, 34)
    Layout.maximumWidth: Layout.preferredWidth >= 0 ? Layout.preferredWidth : Math.ceil(implicitWidth)  // layouts round down

    implicitWidth: Math.max(implicitBackgroundWidth + leftInset + rightInset,
                            implicitContentWidth + leftPadding + rightPadding)
    implicitHeight: Math.max(implicitBackgroundHeight + topInset + bottomInset,
                             implicitContentHeight + topPadding + bottomPadding)

    padding: 6
    horizontalPadding: 10
    spacing: 6
    icon.width: 18
    icon.height: 18
    icon.color: contentColor

    readonly property color contentColor: !control.enabled ? Theme.alpha(Theme.text, 0.35) : control.checked ? Theme.accent : Theme.text

    // Text-only buttons elide when squeezed; IconLabel cannot elide, so buttons with an icon clip instead
    contentItem: Item {
        implicitWidth: control.hasIcon ? iconLabel.implicitWidth : textLabel.implicitWidth
        implicitHeight: control.hasIcon ? iconLabel.implicitHeight : textLabel.implicitHeight

        IconLabel {
            id: iconLabel
            anchors.fill: parent
            visible: control.hasIcon
            clip: true
            spacing: control.spacing
            mirrored: control.mirrored
            display: control.display
            icon: control.icon
            text: control.text
            font: control.font
            color: control.contentColor
        }
        Text {
            id: textLabel
            anchors.fill: parent
            visible: !control.hasIcon
            text: control.text
            font: control.font
            color: control.contentColor
            elide: Text.ElideRight
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
    }

    background: Rectangle {
        implicitWidth: 34
        implicitHeight: 34
        radius: Theme.smallRadius
        color: control.checked ? Theme.alpha(Theme.accent, 0.16)
            : control.down ? Theme.alpha(Theme.text, 0.14)
            : control.hovered && control.enabled ? Theme.alpha(Theme.text, 0.08) : "transparent"
        border.width: control.visualFocus ? 2 : 0
        border.color: Theme.accent
    }
}
